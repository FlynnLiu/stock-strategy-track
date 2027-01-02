#!/usr/bin/env python3
"""
股指期货基差 + 股指期权 PCR 抓取（对冲盘 / 量化拥挤度）—— 供 basis 模块使用。

为什么要基差：量化中性 / 对冲策略的成本直接体现在基差上。
  贴水扩大（年化负得更深）= 对冲需求拥挤 / 中性策略扩容；贴水收敛甚至升水 = 需求转多。
  这是「量化资金」唯一能日频观测的体温计，且与 index-futures（中金所分会员持仓）同源。

口径：
- 基差 = 期货收盘 − 现货指数收盘（同一天，近月合约）
- 基差率 = 基差 / 现货 × 100%
- **年化贴水率 = 基差率 × 365 / 剩余日历天数**（到期日 = 合约月份第三个周五；农历节假日顺延不处理，误差 <2 天）
- PCR = 认沽持仓量 / 认购持仓量（按品种 IO=沪深300 / HO=上证50 / MO=中证1000）
  ⚠️ IC（中证500）在中金所**没有**对应股指期权
- **第二组期权情绪（创业板 / 科创50）—— 只有 ETF 期权，非股指期权**：
  中金所股指期权仅 IO/HO/MO；创业板指、科创50 在中金所**没有**股指期权，
  故用**沪深交易所的 ETF 期权**作情绪代理：创业板ETF期权（159915，深交所）、
  科创50ETF期权（588000，上交所）。产出 `etf_opt` 字段：
    - `pcr_oi` = **未平仓认沽 ÷ 未平仓认购**（自算，见 `etf_opt_stats()` 的⚠️口径说明）
    - `qvix`   = **期权波动率指数 QVIX**（官方编制的全期限综合隐波，⚠️ **不是 25Δ 认沽隐波**）
    - `index_close` = 对照指数收盘（创业板指 sz399006 / 科创50 sh000688）
  ⚠️ 与 IO **可比性有限**：标的（ETF 份额 vs 指数）、交割（实物 vs 现金）、
     参与者结构都不同 → 只宜各自纵向看趋势、不宜横向比绝对值（页面已标注）。
- **隐含波动率（IV）—— 反解而非直接获取**：中金所 CSV **不提供 IV**，只给「今结算」与**官方 Delta**。
  故用 **Black-76**（欧式，标的取**同到期月的期货结算价**）从结算价反解 IV；
  取腿规则见 `iv_block()` 注释；反算 Delta 与官方 Delta 的实测平均绝对误差 **0.0015**（口径一致，可信）。

数据源：中金所每日行情原始 CSV（期货 + 期权，GBK）+ 交易所每日统计（ETF 期权）
      + AKShare QVIX 隐波指数 + 腾讯 K 线（现货指数）。

用法：
    python get-data/fetch_basis.py                 # 增量补齐最近 90 个交易日
    python get-data/fetch_basis.py --days 250      # 回溯更多
    python get-data/fetch_basis.py --date 2026-09-28
    python get-data/fetch_basis.py --backfill-iv   # 只补历史缺失的 IV（不动期货/PCR 字段）
    python get-data/fetch_basis.py --backfill-etf  # 只补历史缺失的 ETF 期权情绪（创业板/科创50）
"""
import argparse
import json
import math
import sys
import time
from calendar import monthcalendar
from datetime import date as _date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from em_api import cffex_futures, cffex_options   # noqa: E402
from em_api import kline_amounts as em_kline_amounts   # noqa: E402 —— ATM 自算用（期权/ETF 日K）
from fetch_data import kline                      # noqa: E402

OUT = ROOT / "basis" / "history.json"
VARIETIES = {"IF": "sh000300", "IH": "sh000016", "IC": "sh000905", "IM": "sh000852"}
OPTION_OF = {"IO": "IF", "HO": "IH", "MO": "IM"}      # 期权品种 → 对应期货品种
SPOT_NAME = {"IF": "沪深300", "IH": "上证50", "IC": "中证500", "IM": "中证1000"}

# ── 第二组期权情绪：创业板 / 科创50（⚠️ 只有 **ETF 期权**，中金所没有对应股指期权）──
# 中金所股指期权只有 IO/HO/MO（→ 沪深300 / 上证50 / 中证1000）；创业板指与科创50
# 在中金所**没有**股指期权，只能用**沪深交易所的 ETF 期权**作情绪代理：
#   创业板ETF期权（159915，深交所，2022-09-19 上市）、科创50ETF期权（588000，上交所，2023-06-05 上市）。
# ⚠️ 与 IO 的**同类性差异**（页面必须标注）：
#   ① 标的：ETF 份额（有跟踪误差/折溢价/分红） ≠ 指数本身；
#   ② 交割：实物交割 ≠ 现金交割；③ 参与者：ETF 期权散户占比更高。
# 所以这两张图与沪深300 那张**可比性有限**，只宜各自纵向看趋势、不宜横向比绝对值。
ETF_OPT = {
    "CYB": {"name": "创业板", "etf": "159915", "market": "SZ",
            "index": "sz399006", "index_name": "创业板指", "from": "2022-09-19"},
    "KCB": {"name": "科创50", "etf": "588000", "market": "SH",
            "index": "sh000688", "index_name": "科创50", "from": "2023-06-05"},
}

# QVIX（期权波动率指数）= 交易所/官方编制的**综合隐波指数**（全行权价、全期限权的加权），
# ⚠️ 与 IO 图的「25Δ 认沽隐波」**不是同一指标**：QVIX 是全期限综合值、不分认沽/认购。
# 但它同向反映「保险贵不贵」，且是**官方编制、一次可取全历史**，故用作这两个品种的隐波代理。
QVIX_FN = {"CYB": "index_option_cyb_qvix", "KCB": "index_option_kcb_qvix"}

# 对照指数（图右轴）—— 与 ETF 期权同标的的价格环境参照
INDEX_OF = {"CYB": "sz399006", "KCB": "sh000688"}

# ── 隐含波动率（Black-76 反解）参数 ──
IV_R = 0.015          # 无风险利率（对 IV 的影响 <0.1pct，可忽略）
IV_TARGET_DTE = 30    # 期限目标：挑 DTE 最接近 30 天的到期月（避开交割周噪声，且跨月自然滚动）
IV_DTE_MIN, IV_DTE_MAX = 7, 90
IV_DELTA_WING = 0.25  # 翼部：按官方 Delta 选 |Δ| 最接近 0.25 的认沽 / 认购
IV_DELTA_ATM = 0.50   # 平值：|Δ| 最接近 0.5

IV_NOTE = (f"IV = Black-76 从「今结算」反解（标的=同到期月期货结算价）；"
           f"取 DTE 最接近 {IV_TARGET_DTE} 天的到期月、按官方 Delta 选 "
           f"{int(IV_DELTA_WING * 100)}Δ 翼；实测反算 Delta 与官方值误差 0.0015")

ETF_OPT_NOTE = ("PCR = 未平仓认沽 ÷ 未平仓认购（交易所每日统计，自算持仓口径；"
                "⚠️ 接口自带「认沽/认购」列在上交所是成交量口径，故不用它）；"
                "QVIX = 官方期权波动率指数（全期限综合隐波，⚠️ 非 25Δ 认沽隐波）")


def _norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _b76(F, K, T, s, kind):
    """Black-76 期权价（欧式，标的为期货）—— 用于 IV 反解的定价与二分。"""
    if T <= 0 or s <= 0:
        return max(0.0, (F - K) if kind == "C" else (K - F))
    d1 = (math.log(F / K) + 0.5 * s * s * T) / (s * math.sqrt(T))
    d2 = d1 - s * math.sqrt(T)
    return math.exp(-IV_R * T) * ((F * _norm_cdf(d1) - K * _norm_cdf(d2)) if kind == "C"
                                  else (K * _norm_cdf(-d2) - F * _norm_cdf(-d1)))


def _iv_solve(price, F, K, T, kind):
    """二分法反解 IV。价格落在无套利边界外（或行权价离标的太远）→ None（不编数据）。"""
    lo, hi = 1e-4, 3.0
    if _b76(F, K, T, lo, kind) > price or _b76(F, K, T, hi, kind) < price:
        return None
    for _ in range(64):
        mid = (lo + hi) / 2
        if _b76(F, K, T, mid, kind) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def third_friday(yyyymm: str) -> _date:
    """合约到期日 = 该月第三个周五（法定节假日顺延不处理，年化误差 <2 天）"""
    y, m = int(yyyymm[:4]), int(yyyymm[4:])
    fridays = [d for d in (_date(y, m, i) for i in range(1, 29)) if d.weekday() == 4]
    return fridays[2] if len(fridays) >= 3 else _date(y, m, 15)


def iv_block(options, futs, day):
    """按品种反解 **IV 结构指标** → {IO: {...}, HO: {...}, MO: {...}}。

    取腿规则（三条，缺一条 IV 就不可比）：
      ① **期限**：在 DTE ∈ [7, 90] 天的到期月里，取 **DTE 最接近 30 天** 的那个
         —— 避开交割周（剩余天数太少时 IV 与 skew 都失真），且跨月时自然滚动；
      ② **标的价**：用**同到期月的期货「结算价」**（不是收盘价）—— 结算价是 IV 反解的通行基准，
         且中金所官方 Delta 亦基于此；
      ③ **选腿按官方 Delta**（不是按行权价远近）：25Δ 认沽/认购各取 |Δ| 最接近 0.25 的一腿，
         平值取 |Δ| 最接近 0.5 的认沽与认购的 IV 均值。只取**持仓量 > 0** 的腿。

    产出字段（单位均为 %）：
      `atm_iv` 平值 IV ｜ `put25_iv` / `call25_iv` 25Δ 认沽 / 认购 IV
      `rr` 风险反转 = put25 − call25（**skew**，正值 = 认沽比认购贵 = 下行保险需求更重）
      `put_skew` = put25 − atm ｜ `expiry` / `dte` / `n_legs` 留痕
    """
    out = {}
    for var in ("IO", "HO", "MO"):
        fut_var = OPTION_OF[var]
        legs = {}
        for o in options:
            if o["variety"] != var or o.get("settle") is None or o.get("delta") is None:
                continue
            f = futs.get(fut_var + o["expiry"])
            if not f or not f.get("settle"):
                continue
            T = (third_friday("20" + o["expiry"]) - day).days / 365
            if not (IV_DTE_MIN / 365 <= T <= IV_DTE_MAX / 365):
                continue
            if o["settle"] <= 0:
                continue
            v = _iv_solve(o["settle"], float(f["settle"]), o["strike"], T, o["kind"])
            if v is None:
                continue
            legs.setdefault((o["expiry"], T), []).append(
                {"kind": o["kind"], "iv": v, "delta": abs(o["delta"]), "oi": o["oi"]})
        if not legs:
            continue
        exp, T = min(legs, key=lambda k: abs(k[1] - IV_TARGET_DTE / 365))
        L = legs[(exp, T)]
        puts = [x for x in L if x["kind"] == "P" and x["oi"] > 0]
        calls = [x for x in L if x["kind"] == "C" and x["oi"] > 0]
        if len(puts) < 3 or len(calls) < 3:          # 腿太少 → 25Δ 选不准，宁缺勿假
            continue

        near = lambda arr, tgt: min(arr, key=lambda x: abs(x["delta"] - tgt))   # noqa: E731
        p25, c25 = near(puts, IV_DELTA_WING), near(calls, IV_DELTA_WING)
        atm = (near(puts, IV_DELTA_ATM)["iv"] + near(calls, IV_DELTA_ATM)["iv"]) / 2
        out[var] = {
            "atm_iv": round(atm * 100, 3),
            "put25_iv": round(p25["iv"] * 100, 3),
            "call25_iv": round(c25["iv"] * 100, 3),
            "rr": round((p25["iv"] - c25["iv"]) * 100, 3),
            "put_skew": round((p25["iv"] - atm) * 100, 3),
            "expiry": exp, "dte": round(T * 365), "n_legs": len(L),
        }
    return out


def etf_opt_stats(date_str):
    """交易所每日统计 → 创业板 / 科创50 **ETF 期权**的 PCR（持仓口径）→ {CYB: {...}, KCB: {...}}

    ⚠️ **口径必须自己算**：接口返回的「认沽/认购」列**两市含义不同** ——
       上交所那列是**成交量**口径（实测 588000：54.06 = 认沽成交量/认购成交量），
       深交所那列叫「认沽/认购持仓比」是**持仓**口径。
       → 一律用 **未平仓认沽 ÷ 未平仓认购** 自算，保证两市同口径，
         也与 IO（中金所 `put_oi / call_oi`）同口径，三张图才能放在一起读。

    ⚠️ **辅助环节，必须可降级**：任一交易所失败只跳过该品种，**绝不抛异常中断主取数**
    （交易所改版/节假日/限流都可能失败，而基差与 IV 是主指标，不能被它拖下水）。

    ⚠️ akshare 在此**函数内延迟 import**（约 2s）：只有用到 ETF 期权时才付这个成本。

    ⚠️ **必须区分两种失败**（2026-10-20 加）：
       · **源未发布** = 当日交易所日统计还没出 → akshare 解析到的表**缺关键列**（实测 16:32 取 10-20
         抛 `KeyError: None of [Index(['合约标的代码', ...])]`，而 10-19 正常 4 行/5 行）。
         这是**每晚的常态**（已由 `heal_recent()` 次日补齐），日志要写「源未发布」而非看起来像代码 bug。
       · **接口结构变了** = 关键列名不再存在 → 必须**报警级别不同**，否则会一直被当成「又没发布」而漏掉。
      两者都用 `df.columns` 缺失来区分不了（都是缺列），故额外看**前一日是否有数据**：
      本函数拿不到历史，故只在日志里写明「缺列 = 多为源未发布；若连续多日如此则查接口」。
    """
    import akshare as ak                                  # 延迟 import，见 docstring
    ds = date_str.replace("-", "")
    out = {}
    # akshare 内部就做列选择 → 当日未发布时**在 `fn(date=...)` 里**抛 KeyError（不是我们这层）。
    # 故用「异常消息里提到这些列名」来识别「表里没有预期列」= 典型的当日未发布。
    EXPECT_COLS = ("合约标的代码", "合约标的名称", "未平仓认购合约数", "认购成交量")
    for key, cfg in ETF_OPT.items():
        try:
            df = (ak.option_daily_stats_szse(date=ds) if cfg["market"] == "SZ"
                  else ak.option_daily_stats_sse(date=ds))
            if df is None or df.empty:
                print(f"     ⏳ {cfg['name']} ETF 期权日统计未发布（{date_str} 返回空表）→ 跳过，次日自愈")
                continue
            m = df[df["合约标的代码"].astype(str) == cfg["etf"]]
            if m.empty:
                continue
            r = m.iloc[0]
            coi, poi = int(r["未平仓认购合约数"]), int(r["未平仓认沽合约数"])
            out[key] = {
                "call_oi": coi, "put_oi": poi,
                "pcr_oi": round(poi / coi, 3) if coi else None,
                "call_vol": int(r["认购成交量"]), "put_vol": int(r["认沽成交量"]),
            }
        except KeyError as e:
            if any(c in str(e) for c in EXPECT_COLS):
                print(f"     ⏳ {cfg['name']} ETF 期权日统计未发布（{date_str} 无预期列）→ 跳过，次日自愈")
            else:                                          # 真的改了字段名 → 要能被看见
                print(f"     ⚠️ {cfg['name']} ETF 期权 PCR 字段缺失（疑似接口改版，需查）：{str(e)[:70]}")
        except Exception as e:                            # noqa: BLE001 —— 见 docstring 降级约定
            print(f"     ⚠️ {cfg['name']} ETF 期权 PCR 取数失败：{type(e).__name__} {str(e)[:60]}")
    return out


def qvix_series():
    """QVIX 隐波指数**一次取全历史** → {date: {CYB: v, KCB: v}}（单位 %）

    创业板 QVIX 自 2022-09-19（其 ETF 期权上市日）、科创50 QVIX 自 2023-06-05 起有值，
    上市前的行是 NaN → `dropna` 跳过。两个接口**各一次请求**即可，成本极低。
    失败 → 返回已取到的部分（可降级，不中断）。

    ⚠️⚠️ **单次失败会固化成永久缺失，所以必须重试**（2026-11-25 发现）：
      反手数的返回体是**分块传输的大表**，实测偶发 `IncompleteRead(68386 bytes read,
      862111 more expected)` —— 两个品种**同一次运行双双失败**。
      而 `etf_complete()` 的判据是「**该日 QVIX 有值才要求这个字段**」：一旦本次没取到，
      `qvix` 字典里那天就是空的 → 判为「完整」→ **以后再也不补**。
      于是「我方网络抖了一下」被**永久写成**「那天源端没有值」，且页面上只表现为一个断点，
      **完全看不出是漏取**。故此处按 3 次退避重试，把「瞬时抓取失败」与「源端确实没更新」分开。
      📌 同日 `sse_shares()` 也是同一类问题（`except: continue` 吞掉整天）——
        **凡「缺失判据依赖本次取到了什么」的取数函数，都必须重试，否则失败会被静默合法化。**
    """
    import akshare as ak                                  # 延迟 import，见 etf_opt_stats
    out, fails = {}, {}
    for key, fn in QVIX_FN.items():
        df, err = None, None
        for attempt in range(3):
            try:
                df = getattr(ak, fn)().dropna(subset=["close"])
                err = None
                break
            except Exception as e:                        # noqa: BLE001
                err = f"{type(e).__name__} {str(e)[:60]}"
                time.sleep(2 + attempt * 3)               # 2s / 5s 退避
        if df is None:
            fails[key] = err
            print(f"     ⚠️ {ETF_OPT[key]['name']} QVIX 取数失败（3 次重试后）：{err}"
                  f" → 本次**该品种整段 qvix 缺失**，且会被判成「源未发布」而不再补取")
            continue
        for _, r in df.iterrows():
            out.setdefault(str(r["date"])[:10], {})[key] = round(float(r["close"]), 2)
        last = str(df["date"].iloc[-1])[:10] if len(df) else "—"
        # 源端比自然日落后 ≥5 天（≈3 个交易日）就明说「源未更新」—— 否则会被当成我方漏取
        if len(df) and last < (_date.today() - timedelta(days=5)).strftime("%Y-%m-%d"):
            print(f"     ℹ️ {ETF_OPT[key]['name']} QVIX 源端最新仅到 {last}"
                  f" → 之后的日子**属源未更新**（不是漏取），页面会画成断点并标注日期")
    return out


def qvix_filled(daily_dates: list, spots: dict, prev_meta: dict | None = None):
    """源值 QVIX + **自算 ATM 兜底** → (qvix_dict, meta)

    `daily_dates` = 需要覆盖的交易日（升序）；`spots` = {key: {date: ETF 收盘}} 提供标的价格。

    流程：
      1. 取源值（`qvix_series()`）；若已覆盖到最新交易日 → 直接返回，**不做任何自算**（省 40+ 请求）
      2. 缺日 → 自算 ATM 隐波（覆盖「源值最新日 −30 天」到最新，保证有重叠窗可校准）
      3. `calibrate()` 求比值中位数与相关性
      4. 拼接：**源值优先，缺失日填自算 × 系数**
    返回的 meta 明确记录哪段是自算、用了多大系数、相关性多少 —— 页面必须原样标注，
    否则读图的人会以为整条蓝线都是官方 QVIX。
    """
    src = qvix_series()
    meta = {"source": "QVIX（官方综合隐波）" if src else "无"}
    if not daily_dates:
        return src, meta
    target = daily_dates[-1]
    src_last = max([d for d, v in src.items() if v] or ["—"])
    if src_last >= target:
        return src, meta                                   # 源值齐全，无缺口

    # 需要覆盖的起点 = 源值最新日往前 30 自然日（保证校准有重叠窗）。
    # ⚠️ **不能再用 `daily_dates[0]` 收口**（2026-12-01 踩到）：`--days 5` 时序列起点就是 5 天前，
    #    一收口就只剩 5 天重叠 → 「重叠期不足 8 天，不校准」→ 自算值与 QVIX 直接拼接、留下台阶。
    #    标的价来自 ETF 日K（limit=120，约半年），覆盖范围远早于序列起点，故无需收口。
    need_from = (datetime.strptime(src_last, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
    print(f"   ⚙️ QVIX 源值止于 {src_last}，最新交易日 {target} → **自算 ATM 隐波兜底**"
          f"（{need_from} 起，用于校准的重叠窗一并计算）")
    auto = etf_atm_iv(need_from, spots, need_to=target)     # ⚠️ 传右端点，否则缓存永不刷新
    if not auto:
        print("     ⚠️ 自算 ATM 隐波为空 → 缺口仍留空（页面画断点）")
        meta["auto"] = "失败"
        return src, meta

    factors, diag = calibrate(src, auto)
    # ⚠️⚠️ **重叠期不足时绝不能把系数打回 1.0**（2026-12-24 惨痛踩到）：
    #    `_opt_chain()` 取的是「**当日挂牌**合约表」，近月（20261223）到期摘牌后，
    #    链里是 20270127 / 20270224，而新挂牌月份只有挂牌日之后的历史 → 自算窗口从 10-19 缩到 11-26，
    #    与 QVIX 源值段（止于 11-18）**重叠归零** → calibrate 返回 ratio=None、factor=1.0
    #    → fill_qvix 把 auto 段 19 天全部按未校准值重写（37.91→33.41 之类）→ 已校准的历史被改坏。
    #    机理：**系数依赖的「重叠窗」和我方历史的「覆盖窗」都由别的对象（挂牌表）决定**。
    #    → 重叠不足就**沿用上一次的已采用系数**（meta.qvix.factors，随库持久化），宁可旧也不回退到 1.0。
    prev_f = ((prev_meta or {}).get("factors") or {})
    for key, d in diag.items():
        if d.get("ratio") is None and prev_f.get(key):
            keep = float(prev_f[key])
            factors[key] = keep
            d["applied"] = keep
            d["kept_prev"] = keep
            d["note"] = f"{d.get('note') or ''}；沿用上次系数 ×{keep:.4f}（绝不回退到 1.0）".lstrip("；")
    for key, d in diag.items():
        if d.get("ratio") is None:
            print(f"     ⚠️ {ATM_ETF[key]['name']}：{d.get('note')}")
        else:
            print(f"     📐 {ATM_ETF[key]['name']} 校准：重叠 {d['n']} 天，"
                  f"**近 {d['near']} 日**比值中位数 {d['ratio']:.3f}"
                  f"（全期 {d['ratio_all']:.3f}、去极值 {d['outliers']} 个、"
                  f"日变化 corr {d['corr']}）→ "
                  + (f"**采用 ×{d['applied']:.3f}**" if d["ok"]
                     else "**相关性过低，不缩放**（按原值画并标注「另一口径」）"))

    merged = {d: dict(v) for d, v in src.items()}
    n_fill = 0
    for d, vals in auto.items():
        if d > target:
            continue
        for key, v in vals.items():
            if src.get(d, {}).get(key) is not None:
                continue                                    # 源值优先，绝不覆盖
            merged.setdefault(d, {})[key] = round(v * factors.get(key, 1.0), 2)
            n_fill += 1
    print(f"     ✅ 自算补齐 {n_fill} 个品种日（{src_last} 之后）")
    meta.update({
        "source": f"QVIX 至 {src_last}，其后为**自算 ATM 隐波**（已校准）",
        "src_last": src_last,
        "auto_since": src_last,
        "n_filled": n_fill,
        "factors": factors,
        "diag": diag,
        "note": ("自算口径 = 单个月份、平值（|K/S−1| 最小）的 call/put 隐波平均，"
                 "Black-Scholes 反解（标的 = ETF 收盘价，r = 1.5%，q = 0，用收盘价而非结算价）；"
                 "**与 QVIX（全期限、全行权价加权）不是同一指标**，仅靠重叠期比值校准水平"),
    })
    return merged, meta


# ══════════════════════════════════════════════════════════════════════
# ETF 期权 ATM 隐波（QVIX 停更后的**自算兜底**）
# ══════════════════════════════════════════════════════════════════════
# 背景（2026-12-01 实测）：QVIX 的唯一来源是第三方站点 optbbs 的 `k.csv`，
#   该站在 **2026-11-19 起整行清空**（11-17/11-18 已出现 `#VALUE!`/`#NAME?`，Excel 公式算坏）。
#   交易所日统计只给成交量/持仓量、**不给结算价**，官方 QVIX 接口也不对外开放
#   → **拿不到就只能自算**。
#
# ⚠️⚠️ 自算值 **≠ QVIX，必须校准后才能接在它后面**：
#   QVIX 是**全行权价、全期限**的加权综合指数；本函数只算**单个到期月、平值单点**的隐波。
#   两者量级差很大（实测 2026-11-18：科创50 QVIX = 75.5，而同月 ATM ≈ 50）——
#   直接拼接会在图上留一个**肉眼可见的台阶**，而且会让人误以为「隐波一天掉了 25 个点」。
#   → 故用 `calibrate()` 在重叠期按**比值中位数**缩放，并报告相关系数；
#     相关性不足时不硬缩放（如实标注「另一口径」）。
ATM_ETF = {
    "CYB": {"etf": "159915", "market": "SZ", "prefix": "12.", "name": "创业板ETF"},
    "KCB": {"etf": "588000", "market": "SH", "prefix": "10.", "name": "科创50ETF"},
}
ATM_K_HALF = 5        # 以当前平值为中心，上下各取 5 档行权价（±5×0.05）
ATM_DTE_MIN = 3       # 剩余自然日 <3 天不参与（临期 IV 极不稳定）
ATM_CACHE = ROOT / "basis" / "raw" / "opt_kline_cache.json"


def _opt_chain(key: str):
    """该 ETF 的期权合约表 → [{code, K, expiry, kind}]（只取**当月**，最多两个到期月）

    合约清单来自交易所「当日挂牌合约」接口，**行权价与到期日是静态属性**、不随时间变，
    故用它 + 历史日K 即可反推任意历史日的 ATM 合约。
    """
    import akshare as ak
    cfg = ATM_ETF[key]
    try:
        df = (ak.option_current_day_szse() if cfg["market"] == "SZ"
              else ak.option_current_day_sse())
    except Exception as _e:                                # noqa: BLE001 —— 辅助环节，失败不得打断主取数
        # ⚠️ 2026-12-26 实测：交易所合约表接口遇到本地代理 ProxyError 直接抛到 main → 整个 fetch_basis 退出码 1
        #    （连基差主表都没写）。任何「辅助取数」都必须自己吞掉网络异常、降级为空。
        print(f"     ⚠️ {cfg['name']} 期权合约表取数失败（{type(_e).__name__}）→ 本次跳过自算")
        return []
    if df is None or df.empty:
        return []
    sub = (df[df["标的证券简称(代码)"].astype(str).str.contains(cfg["etf"])]
           if cfg["market"] == "SZ"
           else df[df["标的券名称及代码"].astype(str).str.contains(cfg["etf"])])
    kind_col = "合约类型" if cfg["market"] == "SZ" else "类型"
    out = []
    for _, r in sub.iterrows():
        try:
            exp = str(r["到期日"]).replace("-", "")[:8]
            out.append({"code": str(r["合约编码"]).strip(), "K": float(r["行权价"]),
                        "expiry": exp, "kind": "C" if str(r[kind_col]).startswith("认购") else "P"})
        except Exception:                                  # noqa: BLE001 —— 单行脏数据跳过
            continue
    # 只留最近两个到期月（当月 + 次月）：更远的月份流动性差、且与 QVIX 口径无关
    exps = sorted({o["expiry"] for o in out})[:2]
    return [o for o in out if o["expiry"] in exps]


def _opt_close(code: str, prefix: str, need_from: str, need_to: str = "") -> dict:
    """单个期权合约的历史日收盘价 → {date: close}；带**文件缓存**（避免每天重拉 40+ 个合约）

    ⚠️ 用**收盘价**而非结算价：交易所日统计不给结算价，东财日K也不含该字段。
       对 ETF 期权（到期日近、标的价格低）两者差异通常在千分之几，用于隐波**趋势**足够；
       **水平的系统性偏差交给与 QVIX 的校准吸收**（见 `calibrate`）。

    ⚠️⚠️ **缓存有效性必须看「要不要最新日」，不能只看「有没有覆盖起点」**（2026-12-03 修）：
       原判据是 `max(cache) >= need_from`（窗口起点），而窗口起点固定在过去 30 天，
       所以**第一天写进缓存后，之后每天都会命中缓存、再也不刷新** →
       12-02 那天的隐波一直是 `null`（自算窗口明明覆盖了，但缓存里没有那天）。
       症状和「源端没发布」一模一样，极难发现 —— 因为它只在**新增交易日**上表现为空值。
       📌 **通用：缓存判据要盯住「数据的右端点」，不是左端点**；
         凡是 `>= start` 这种写法，先问一句「那新数据怎么进来」。

    ⚠️⚠️ **但「盯右端点」会带来另一个极端：当天重复触发全量重拉**（2026-12-04 修）。
       盘前跑时 `need_to` 是**今天**，而行情只到**昨天** → `max(cache) < need_to` 恒成立
       → 202 个合约每次都重打一轮，1.1s 节流 ⇒ **3~4 分钟**，而且同一天跑几次都重来。
       → 加「**当日尝试过就不再重试**」标记（`cache["__tried"][code] = 今天`）：
         数据补充靠**下一个交易日**的第一次运行，同一天内重复跑直接复用。
       📌 **缓存要有两个概念：「数据到哪天」与「哪天试过」** —— 只看前者必然反复重打，
         只看后者会永久漏数。两者都要，才能既正确又不慢。
    """
    cache = {}
    if ATM_CACHE.exists():
        try:
            cache = json.load(open(ATM_CACHE))
        except Exception:                                  # noqa: BLE001 —— 缓存坏了就重建
            cache = {}
    got = cache.get(code) or {}
    tried = (cache.get("__tried") or {}).get(code) or ""
    today = _date.today().strftime("%Y-%m-%d")
    if got and (not need_to or max(got) >= need_to):
        return got
    if got and tried == today:                             # 今天已试过（行情还没到 need_to）→ 不再重打
        return got
    try:
        rows = em_kline_amounts(f"{prefix}{code}", limit=120, fqt=0, retries=1)
    except Exception:                                      # noqa: BLE001 —— 辅助环节，失败即降级
        cache.setdefault("__tried", {})[code] = today
        return got
    for r in rows:
        got[r["date"]] = float(r["close"])
    cache[code] = got
    cache.setdefault("__tried", {})[code] = today
    ATM_CACHE.parent.mkdir(parents=True, exist_ok=True)
    try:
        json.dump(cache, open(ATM_CACHE, "w"), ensure_ascii=False)
    except Exception:                                      # noqa: BLE001
        pass
    return got


def _iv_call_put(S, K, T, price, is_call, r=IV_R):
    """Black-Scholes（q=0）反解隐波 → % ；无解返回 None

    ⚠️ ETF 期权的标的是**现货 ETF**（不是期货）→ 用 BS 而非 Black-76；
       国债逆回购利率量级下 r 影响 <0.1pct，取 `IV_R` 即可。
    """
    if not (S and K and T > 0 and price and price > 0):
        return None
    intr = max(0.0, (S - K) if is_call else (K - S))
    if price <= intr + 1e-6:                               # 价格低于内在价值 → 无法反解
        return None

    def diff(sig):
        d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / (sig * math.sqrt(T))
        d2 = d1 - sig * math.sqrt(T)
        if is_call:
            return S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2) - price
        return K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1) - price

    lo, hi = 0.005, 5.0
    flo, fhi = diff(lo), diff(hi)
    if flo * fhi > 0:
        return None
    for _ in range(80):                                    # 二分，精度远高于需求
        mid = (lo + hi) / 2
        fm = diff(mid)
        if abs(fm) < 1e-7:
            break
        if flo * fm <= 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return round((lo + hi) / 2 * 100, 2)


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def etf_atm_iv(need_from: str, spot_of: dict, need_to: str = ""):
    """自算 ATM 隐波 → {date: {CYB: %, KCB: %}}

    `spot_of` = {key: {date: ETF 收盘价}}（标的价，必须与期权同标的）
    `need_to` = 需要覆盖到的**最后一天**（缺省取标的价的最大日期）—— 传它是为了让
    `_opt_close()` 的缓存判据盯住右端点，否则新增交易日永远补不进来（见该函数说明）。
    逐日取「|K/S − 1| 最小」的行权价，同档 call / put 各反解一次取平均：
    单腿会吃到买卖价差与流动性偏差，双边平均能抵消一部分。
    """
    out = {}
    for key, cfg in ATM_ETF.items():
        chain = _opt_chain(key)
        if not chain:
            print(f"     ⚠️ {cfg['name']} ATM 隐波：拿不到合约清单 → 自算跳过")
            continue
        spot = spot_of.get(key) or {}
        if not spot:
            print(f"     ⚠️ {cfg['name']} ATM 隐波：缺标的价 → 自算跳过")
            continue
        # ⚠️ **按标的价带宽裁剪合约**（2026-12-04 加）：原来整两个月全取（CYB 110 + KCB 92 = 202 个），
        #    每个合约一次请求 × 1.1s 节流 ≈ 3~4 分钟，是日常更新最大的时间黑洞。
        #    每天其实只用「|K/S−1| 最小的那一档」，故只保留覆盖**窗口内标的价区间**（上下各留 15%）
        #    的行权价即可 —— 实测 202 → 约 30 个，1/6 的请求量。
        #    ⚠️ 带宽按**窗口内 min/max** 取，不是按最新价：回溯 30 天标的价格会走，只按最新价裁会漏。
        # ⚠️⚠️ **只拉「每天真正会用到」的那几个行权价**（2026-12-04 二次优化）：
        #    第一版按标的价 ±15% 带宽裁（202 → 约 50 个），实测仍要 **5 分钟** ——
        #    因为这个站单请求失败就要等满 20s 超时，50 个合约 = 最坏 16 分钟。
        #    真正的关键事实：**每天只取 `|K/S−1|` 最小的那一档**，34 天窗口里通常只涉及
        #    2~4 个行权价（call/put 各一）→ 只需拉这十几个合约，1/10 的请求量。
        #    行权价网格来自合约元数据（不耗请求），所以可以「先算出需要哪几档，再去拉价格」。
        #    📌 **优化取数不是「少拉一点」，而是「先算出最小必要集」** —— 前者靠猜（带宽要拍），
        #      后者是可推导的，且不会因为标的走远而漏数。
        _ks_by_exp = {}
        for o in chain:
            _ks_by_exp.setdefault(o["expiry"], set()).add(o["K"])
        _ks_sorted = {e: sorted(v) for e, v in _ks_by_exp.items()}
        need_ks = set()
        for d, S in spot.items():
            if d < need_from or not S:
                continue
            for exp, ks in _ks_sorted.items():
                # 取最近档 **以及左右各一档**：某天最近档可能当天无成交（薄合约），
                # 只取单档会让那天算不出隐波（实测：单档 → 34 天掉到 30 天）。
                i = min(range(len(ks)), key=lambda j: abs(ks[j] / S - 1))
                for j in (i - 1, i, i + 1):
                    if 0 <= j < len(ks):
                        need_ks.add(ks[j])
        chain = [o for o in chain if o["K"] in need_ks]
        prices = {}
        _to = need_to or max(spot)                          # 缓存判据要盯的右端点
        for o in chain:
            got = _opt_close(o["code"], cfg["prefix"], need_from, _to)
            if got:
                prices[o["code"]] = got
        if not prices:
            print(f"     ⚠️ {cfg['name']} ATM 隐波：合约日K 全部为空 → 自算跳过")
            continue
        # ⚠️⚠️ **必须按 (到期月, 行权价) 成对取腿，绝不能只按 K 匹配**（2026-12-12 修，代价很大）
        #   原实现选档时只记 `(K, T)`、算 IV 时只判 `o["K"] != K` —— 而 `_opt_chain` 保留
        #   最近**两个**到期月，**同一个行权价在两个月里都存在**（2.35 档在 20261223 与 20270127 都有），
        #   于是「四条腿一起平均」：12 月 C/P 各算一次 + 1 月 C/P 各算一次（1 月的腿还被套上了
        #   12 月的 T=13 天 → IV 被系统性抬高）。实测 12-10 创业板自算 = 62.93，
        #   而 (37.46+53.90+74.47+85.88)/4 = 62.9275 —— 逐位吻合。
        #   更糟的是 **腿数每天不一样**：12-11 十二月合约的日K缺行（东财当天没给），
        #   只剩 1 月的一条 put 腿 → 90.37（比真实平值 ~45 高一倍）→ 校准后 QVIX 从 71.4 跳到 102.53。
        #   📌 **症状是「平时勉强能看、个别日突然跳」**，而跳的那天恰好是「某条腿缺价」的日子 ——
        #     这类 bug 不会被平均值抹平，因为**参与平均的样本集合每天在变**。
        #   📌 通用：**凡是「先按某个维度选档、再按另一个维度取数」的地方，两个维度必须全程带着走**
        #     （这里选档看 K、取价要看 K+expiry，而原代码把 expiry 丢在了 best 里）。
        #   选月规则：**到期月升序 → 取第一个「当天至少有价」的月份**（近月优先，近月缺价才退次月）；
        #   退次月时 T 用**该月自己的** T，否则又回到「拿近月 T 套远月价」的老毛病。
        by_exp_k = {}                                      # (expiry, K) → [call, put...]
        for o in chain:
            if o["code"] in prices:
                by_exp_k.setdefault((o["expiry"], o["K"]), []).append(o)
        n_ok = 0
        n_fallback = 0
        n_single = 0     # 只有一条腿（call 或 put 无价）的天数 —— 见下 ⚠️
        for d, S in spot.items():
            if d < need_from or not S:
                continue
            _d0 = datetime.strptime(d, "%Y-%m-%d").date()
            pick = None
            for exp in sorted({e for e, _ in by_exp_k}):    # 到期月升序 = 近月优先
                try:
                    T = (datetime.strptime(exp, "%Y%m%d").date() - _d0).days
                except Exception:                          # noqa: BLE001
                    continue
                if T < ATM_DTE_MIN:
                    continue
                ks = sorted({k for e, k in by_exp_k if e == exp})
                K = min(ks, key=lambda k: abs(k / S - 1))
                legs = by_exp_k.get((exp, K)) or []
                if not any(prices[o["code"]].get(d) for o in legs):
                    continue                               # 该月当天整档无价 → 试下一个到期月
                pick = (exp, K, T, legs)
                break
            if not pick:
                continue
            exp_used, K, days, legs = pick
            if exp_used != min(sorted({e for e, _ in by_exp_k})):
                n_fallback += 1
            ivs = []
            for o in legs:                                 # 同月同档 call + put
                px = prices[o["code"]].get(d)
                v = _iv_call_put(S, K, days / 365, px, o["kind"] == "C")
                if v:
                    ivs.append(v)
            if ivs:
                out.setdefault(d, {})[key] = round(sum(ivs) / len(ivs), 2)
                n_ok += 1
                # ⚠️ 只有一条腿时也照算（沿用既有口径），但必须**显式暴露**：
                #    2026-12-21 实测 —— 近月(20261223)只剩 DTE=2、被 ATM_DTE_MIN 跳过 → 退用次月(20270127)，
                #    次月流动性差：创业板只有 call 有价、科创50 只有 put 有价 → 各只有 1 条腿。
                #    单腿 IV 吃买卖价差与偏斜（put IV 天然高于 call）→ 序列会跳，必须让人看见。
                if len(ivs) < 2:
                    n_single += 1
        if n_ok:
            _fb = f"；其中 {n_fallback} 天近月缺价→退用次月" if n_fallback else ""
            _fs = (f"；⚠️ 其中 {n_single} 天**只有单腿**（call/put 一侧无价，"
                   f"值受偏斜影响、偏低可信）") if n_single else ""
            print(f"     ✅ {cfg['name']} ATM 隐波自算：{n_ok} 天（{need_from} 起，"
                  f"取 |K/S−1| 最小档的 call/put 平均，**按到期月成对**）{_fb}{_fs}")
    return out


def calibrate(src: dict, auto: dict, lookback: int = 40, near: int = 6):
    """把**自算 ATM** 校准到 **QVIX 水平** → ({key: 缩放系数}, {key: 诊断})

    **缩放系数取「接续点附近 `near` 个重叠日的比值中位数」**（不是全期中位数）。

    ⚠️⚠️ **为什么必须用近期、不能用全期**（2026-12-01 实测）：比值本身在**漂移** ——
       科创50 在 10-20~11-06 的 QVIX/ATM ≈ **1.0**，11-11 之后升到 **1.28~1.50**
       （QVIX 含尾部与远月，行情转急时它比单月平值飙得更快）。
       用全期中位数（1.07）去缩放，接续处会从 QVIX 的 75.5 **断崖到 56.3** ——
       恰恰制造了校准本要消除的那个台阶；用近 6 日中位数（1.436）则 11-18 的 75.5 → 11-19 的 75.5，无缝。
       📌 **校准的目的是「让接缝平滑」，不是「让全期平均对得上」** —— 系数该在接缝处取值。

    ⚠️ **相关性用全期（去极值）算**：它的作用是判断「两序列方向是否同步」，
       这属方法层的判断，样本越多越可靠；与「水平缩放取哪段」是两个不同的问题。

    ⚠️⚠️ **相关性必须去极值后再算**：QVIX 源站自己在 11-12/11-13 就吐出了 18.2 / 56.5
       这种坏值（前后分别是 36.6 / 45.3），单日跳 25 点以上。含坏点时创业板 corr = 0.077
       （看起来「完全无关」），剔除 |ΔQVIX|>25 后为 **0.268** —— 差距全在源数据的毛刺上。
       **把源的错误归到自算头上，会错判成「方法不可用」。**
    ⚠️ **阈值 0.2**：只要方向大致同步就允许缩放（缩放只调水平、不改形状），
       <0.2 才认为连方向都对不上 → 不缩放、如实标注「另一口径」。
    """
    factors, diag = {}, {}
    for key in ATM_ETF:
        pairs = [(d, src[d][key], auto[d][key]) for d in sorted(auto)
                 if src.get(d, {}).get(key) and auto.get(d, {}).get(key)]
        pairs = pairs[-lookback:]
        if len(pairs) < 8:
            diag[key] = {"n": len(pairs), "note": "重叠期不足 8 天，不校准（按原值）",
                         "corr": None, "ratio": None, "applied": 1.0, "ok": True}
            factors[key] = 1.0
            continue

        def med_of(seq):
            s = sorted(q / a for _, q, a in seq if a > 0)
            return s[len(s) // 2] if s else None

        med_all = med_of(pairs)
        near_pairs = pairs[-near:] if len(pairs) >= near else pairs
        med_near = med_of(near_pairs)

        dq = [pairs[i][1] - pairs[i - 1][1] for i in range(1, len(pairs))]
        da = [pairs[i][2] - pairs[i - 1][2] for i in range(1, len(pairs))]
        # 去极值：源端坏值会产生 |Δ| 几十点的单日跳变，会把相关性压到 0
        kept = [(x, y) for x, y in zip(dq, da) if abs(x) <= 25]
        n_out = len(dq) - len(kept)
        corr = None
        if len(kept) >= 6:
            mq = sum(x for x, _ in kept) / len(kept)
            ma = sum(y for _, y in kept) / len(kept)
            cq = sum((x - mq) * (y - ma) for x, y in kept)
            vq = math.sqrt(sum((x - mq) ** 2 for x, _ in kept))
            va = math.sqrt(sum((y - ma) ** 2 for _, y in kept))
            corr = round(cq / (vq * va), 3) if vq and va else None
        ok = bool(corr is None or corr >= 0.2)
        use = (med_near or med_all or 1.0) if ok else 1.0
        factors[key] = round(use, 4)
        diag[key] = {"n": len(pairs), "ratio": round(med_near, 4) if med_near else None,
                     "ratio_all": round(med_all, 4) if med_all else None,
                     "near": len(near_pairs), "corr": corr, "outliers": n_out,
                     "applied": round(use, 4), "ok": ok}
    return factors, diag


def fill_qvix(store: dict, qvix: dict, src_last: str = "", keep_old_keys=None, recent_n: int = 5) -> int:
    """把 qvix 字典里的值**回填**进已有 daily 的 `etf_opt`（纯本地，不取数）→ 补了几处

    ⚠️ **为什么需要它**（2026-12-01 踩到）：`qvix_filled()` 只返回合并后的字典，
       而历史日**不会重新进入待取队列**（`todo` 只含 `dates` 里缺的日，`heal_recent` 只看最近 5 天）。
       于是 11-19/11-20/11-23 这类「已有 PCR、只缺 qvix」的日子**永远不会被重写** ——
       自算值算出来了却写不进库，页面上恰好是接缝处三天断点。
       📌 **通用**：凡是「补齐了一个外部字典」就要问一句「消费方读的是这个字典，还是库里的字段」。
       以前 QVIX 每晚发布、`heal_recent` 顺带修掉，掩盖了这个缺口；源一停更就暴露了。

    ⚠️ **`src_last` 之后的日子允许覆盖**：那些位置的 qvix 只可能是**上一轮自算**写进去的。
       校准系数会随重叠窗滚动而变（本次 CYB 1.135 / KCB 1.409，上一轮可能不同），
       若按「已有值不覆盖」处理，库里会永久留着**旧系数算出的值** → 同一条线前后两套系数。
       源值段（≤ src_last）仍一律不覆盖。
    """
    n = 0
    _rows = store.get("daily") or []
    _n = len(_rows)
    for _i, x in enumerate(_rows):
        vals = (qvix or {}).get(x["date"]) or {}
        if not vals:
            continue
        eo = x.setdefault("etf_opt", {})
        auto_seg = bool(src_last) and x["date"] > src_last
        _recent = _i >= _n - recent_n          # 最近 N 个交易日：允许「初值→终值」回填
        for k, v in vals.items():
            if v is None:
                continue
            e = eo.setdefault(k, {})
            # ⚠️ 系数是「沿用旧值」(kept_prev) 时说明本次**无法重算校准**（重叠窗被挂牌表搞没了）→
            #    不能再重写较早的自算段（会用新挂牌月合约重算、与旧值口径不同 → 又改一批历史）。
            #    但**最近 recent_n 天仍允许覆盖**（初值→终值的回填，如单腿补成双腿）——两者要分开。
            if keep_old_keys and k in keep_old_keys and e.get("qvix") is not None and not _recent:
                continue
            if e.get("qvix") is None or auto_seg:
                if e.get("qvix") != v:
                    n += 1
                e["qvix"] = v
    return n


def _etf_block(date_str, qvix=None, idx=None):
    """ETF 期权情绪块 = PCR（交易所统计）+ QVIX（隐波指数）+ 对照指数收盘，**按品种合并**。

    三个源互相独立（任一挂了另外的仍可用），故一律 setdefault 合并而非覆盖。
    取不到任何东西 → `{}`（调用方据此判断不写入）。
    """
    eo = {k: dict(v) for k, v in etf_opt_stats(date_str).items()}
    for k, v in ((qvix or {}).get(date_str) or {}).items():
        eo.setdefault(k, {})["qvix"] = v
    for k, code in INDEX_OF.items():
        c = ((idx or {}).get(code) or {}).get(date_str)
        if c is not None:
            eo.setdefault(k, {})["index_close"] = c
    return eo


def fetch_day(date_str, spots, qvix=None, idx=None):
    fut = cffex_futures(date_str)
    if not fut:
        return None
    try:
        day = _date(*map(int, date_str.split("-")))
    except ValueError:
        return None

    out = {"date": date_str, "varieties": {}, "pcr": {}}

    for var, code in VARIETIES.items():
        cons = sorted(c for c in fut if c.startswith(var))
        if not cons:
            continue
        near = cons[0]
        f = fut[near]
        spot = spots.get(code, {}).get(date_str)
        if spot is None or f.get("close") is None:
            continue
        basis = f["close"] - spot
        basis_pct = basis / spot * 100
        expiry = third_friday("20" + near[-4:])       # 合约代码为 YYMM（如 IF2610）
        days = (expiry - day).days
        ann = basis_pct * 365 / days if days > 0 else None
        out["varieties"][var] = {
            "spot_name": SPOT_NAME[var], "spot": round(spot, 2), "near": near,
            "expiry": expiry.strftime("%Y-%m-%d"), "days_left": days,
            "fut_close": f["close"],
            "basis": round(basis, 2), "basis_pct": round(basis_pct, 3),
            "ann_pct": round(ann, 2) if ann is not None else None,
            "oi": f.get("oi"), "oi_chg": f.get("oi_chg"), "volume": f.get("volume"),
            "all_oi": sum(fut[c].get("oi") or 0 for c in cons),
            "all_volume": sum(fut[c].get("volume") or 0 for c in cons),
        }

    # 期权：PCR（按品种汇总所有到期月份）+ IV 结构（按品种选 30 天期、25Δ 翼）
    opt_rows = cffex_options(date_str)
    for o in opt_rows:
        p = out["pcr"].setdefault(o["variety"], {"call_oi": 0, "put_oi": 0,
                                                 "call_vol": 0, "put_vol": 0, "rows": 0})
        p["rows"] += 1
        if o["kind"] == "C":
            p["call_oi"] += o["oi"]
            p["call_vol"] += o["volume"]
        else:
            p["put_oi"] += o["oi"]
            p["put_vol"] += o["volume"]
    for v, p in out["pcr"].items():
        p["pcr_oi"] = round(p["put_oi"] / p["call_oi"], 3) if p["call_oi"] else None
        p["pcr_vol"] = round(p["put_vol"] / p["call_vol"], 3) if p["call_vol"] else None
        p["fut"] = OPTION_OF.get(v)
    out["iv"] = iv_block(opt_rows, fut, day)

    # 第二组情绪：创业板 / 科创50（ETF 期权 PCR + QVIX + 对照指数）
    eo = _etf_block(date_str, qvix, idx)
    if eo:
        out["etf_opt"] = eo
    return out



# ── K 线兜底（2026-12-26 加）：腾讯三域名同时 501 时，改用本项目自己已取好的本地日线 ──
#   背景：12-26 上午更新时 ifzq.gtimg.cn / proxy.finance.qq.com / web.ifzq.gtimg.cn **全部 501**，
#   且 push2his 也 ConnectionError → 指数收盘取不到，basis 直接抛错停在 12-24。
#   而当天 index-futures / etf-flow 已先跑完（它们取数时源还是通的），futures_all.json / snapshot.json 里
#   已有同一交易日的 `hs300_close` 等与 ETF 收盘价 → 可以无损顶替（同源、同前复权口径）。
_LOCAL_K = {
    "sh000300": ("futures", "hs300_close"), "sh000016": ("futures", "sz50_close"),
    "sh000905": ("futures", "zz500_close"), "sh000852": ("futures", "zz1000_close"),
    "sz399006": ("futures", "cyb_close"), "sh000001": ("futures", "sh_close"),
    "sh588000": ("etf", "588000"), "sz159915": ("etf", "159915"),
}


def _local_kline(sym: str):
    """本地已取日线（futures_all.json 指数收盘 / snapshot.json ETF 收盘）→ [{date, close}]，无则 None"""
    if sym == "sh000688":
        # 科创50 指数（000688）不在 futures_all 里（那里存的是 588000 ETF 价）→ 新浪指数源兜底
        try:
            import akshare as ak
            df = ak.stock_zh_index_daily(symbol=sym)
            return [{"date": str(r["date"]), "close": float(r["close"])}
                    for _, r in df.tail(400).iterrows()]
        except Exception:                                  # noqa: BLE001
            return None
    src = _LOCAL_K.get(sym)
    if not src:
        return None
    try:
        if src[0] == "futures":
            rows = json.load(open(ROOT / "index-futures" / "futures_all.json"))["daily"]
            return [{"date": r["date"], "close": r[src[1]]} for r in rows if r.get(src[1])]
        rows = json.load(open(ROOT / "etf-flow" / "snapshot.json"))["daily"]
        return [{"date": r["date"], "close": r["rows"][src[1]]["price"]}
                for r in rows if (r.get("rows") or {}).get(src[1], {}).get("price")]
    except Exception:                                      # noqa: BLE001
        return None


def kline_or_local(sym, d0, d1, limit=400, fresh=True):
    """kline() 失败时退到本地已取日线（会打印警告）；两边都没有才 raise。"""
    try:
        return kline(sym, d0, d1, limit, fresh=fresh)
    except Exception as e:                                 # noqa: BLE001
        rows = _local_kline(sym)
        if not rows:
            raise
        print(f"   ⚠️ K 线 {sym} 取数失败（{type(e).__name__}）→ **改用本地已取日线**（{len(rows)} 天）")
        return rows


def index_close(d0, d1):
    """创业板指 / 科创50 的收盘序列（两张新图的右轴对照）→ {code: {date: close}}。

    失败只跳过该指数（可降级）；卡片/表格不依赖它，只有图的右轴会缺。
    """
    out = {}
    for code in INDEX_OF.values():
        try:
            out[code] = {r["date"]: r["close"]
                         for r in kline_or_local(code, d0, d1, 1600, fresh=True)}
        except Exception as e:                            # noqa: BLE001
            print(f"     ⚠️ 对照指数 {code} 取数失败：{type(e).__name__} {str(e)[:60]}")
    return out


def load():
    if OUT.exists():
        return json.load(open(OUT))
    return {"meta": {"source": "中金所每日行情 CSV（期货 + 期权）+ 腾讯 K 线（现货指数）",
                     "built": None}, "daily": []}


def backfill_iv(store):
    """**只补历史缺失的 IV**，不动既有 varieties / pcr 字段（因此绝不会因取数波动丢数据）。

    逐日取一次中金所 CSV（期货结算价 + 期权结算价/Delta）→ `iv_block()`；
    成功写 `x["iv"]`，失败也写 `{}` 占位（**幂等**：下次运行直接跳过，不会反复重试；
    若要强制重算，先删掉对应 `iv` 字段或跑 `--rebuild`）。
    """
    daily = store["daily"]
    todo = [x for x in daily if "iv" not in x]
    print(f"待补 IV：{len(todo)} / {len(daily)} 天（已有 iv 字段的跳过）")
    ok = empty = 0
    for i, x in enumerate(todo, 1):
        ds = x["date"]
        try:
            day = _date(*map(int, ds.split("-")))
            fut = cffex_futures(ds.replace("-", ""))
            ivs = iv_block(cffex_options(ds.replace("-", "")), fut, day)
        except Exception as e:                              # 瞬时网络失败 → 占位，不中断
            print(f"  {ds}: 失败 {type(e).__name__} {str(e)[:60]}")
            ivs = {}
        x["iv"] = ivs
        ok += bool(ivs)
        empty += not ivs
        if i % 20 == 0:
            print(f"  进度 {i}/{len(todo)}（有数据 {ok} / 空 {empty}）", flush=True)
    store["meta"]["built"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    store["meta"]["iv_note"] = IV_NOTE
    OUT.parent.mkdir(parents=True, exist_ok=True)
    json.dump(store, open(OUT, "w"), ensure_ascii=False, indent=1)
    print(f"✅ IV 补齐完成：有数据 {ok} 天 / 空 {empty} 天 → {OUT}")
    for x in reversed(daily):
        if x.get("iv"):
            io = x["iv"].get("IO") or {}
            print(f"   最新有 IV 的日期 {x['date']}：IO {io.get('expiry')} DTE={io.get('dte')} "
                  f"ATM={io.get('atm_iv')} P25={io.get('put25_iv')} C25={io.get('call25_iv')} "
                  f"RR={io.get('rr')}")
            break
    return 0


def _f(v, spec="+"):
    """None-safe 数值格式化（**仅供打印**）—— None → `--`。

    ⚠️ **这不是洁癖，而是真实踩到的 bug**（2026-10-16 交割日实测）：
       交割日 `days_left == 0` → `ann_pct` 按设计为 `None`（分母为 0 无意义），
       而汇总打印写了 `f"{x['ann_pct']:+}"` → **`TypeError: unsupported format string
       passed to NoneType.__format__`** → **进程退出码 1**。
       数据其实已正确写盘（打印在 `json.dump` 之后），但 `update.py` 会把该模块判为失败
       并**中止其后续的页面生成步骤** → 页面停在上一交易日。
    → **教训：算出来的字段（可缺失）不要直接塞进带格式符的 f-string，一律过一层 None 守卫。**
      每种「按设计会为 None」的状态都要想到：交割周（年化）、源未发布（etf_opt 的 pcr_oi/qvix）。
    """
    return "--" if v is None else format(v, spec)


def etf_complete(x, qvix=None, idx=None):
    """某日的 `etf_opt` 是否**完整**（供 `backfill_etf` 与 `heal_recent` 共用判据）。

    ⚠️ 判据是「**完整性**」而非「字段存在」：
      · 每个品种必须已有 `pcr_oi`；
      · 若该日 **QVIX 有值**，则该品种还必须有 `qvix`；
      · 若该日 **对照指数有值**，则该品种还必须有 `index_close`。
    → 这样「源当晚还没发布」的日子会被判为不完整、**下次运行继续重试**，而不是被误判成已完成。

    ⚠️ 之所以不能只看「字段存在」：ETF 期权 PCR 与 QVIX 属**盘后较晚 / 次日发布**，
       而抓取通常在收盘后不久运行 → **当天必然缺**（实测 10-15 16:31 跑更新时，
       交易所日统计返回空表、QVIX 最新仅到 10-14）。若只按「日期已在库里就跳过」，
       这些字段会**永远空着**。
    """
    eo = x.get("etf_opt") or {}
    for k in ETF_OPT:
        e = eo.get(k) or {}
        if "pcr_oi" not in e:
            return False
        if (qvix or {}).get(x["date"], {}).get(k) is not None and "qvix" not in e:
            return False
        code = INDEX_OF.get(k)
        if idx and (idx.get(code) or {}).get(x["date"]) is not None and "index_close" not in e:
            return False
    return True


def heal_recent(store, qvix=None, idx=None, days=5):
    """**日常取数后的末尾自愈**：最近 `days` 个交易日的 `etf_opt` / `iv` 不完整就重取一次。

    ⚠️ **为什么必须有这一步**（2026-10-15 暴露）：日常更新只取「库里没有的日期」
       （`todo = [d for d in dates if d not in done]`），而 ETF 期权 PCR / QVIX
       是**盘后较晚或次日**才发布 —— 收盘后立刻跑时它们必然还没出，于是**当天数据永远缺**，
       除非手工跑 `--backfill-etf`。加这一步后，**第二天再跑日常更新就会自动补齐前一天**。

    ⚠️ 只扫**末尾 `days` 天**（默认 5）：再往前的不完整记录交给 `--backfill-etf` 全量通道，
       避免日常更新为了历史缺口反复付请求成本。

    返回 (补到几天, 仍缺几天)。
    """
    daily = store["daily"]
    if not daily:
        return 0, 0
    qvix = qvix or qvix_series()
    tail = daily[-days:]
    idx = idx or index_close(tail[0]["date"], tail[-1]["date"])
    fixed = still = 0
    for x in tail:
        need = []
        if not etf_complete(x, qvix, idx):
            need.append("etf_opt")
        if not x.get("iv"):                     # iv 缺或为空 → 中金所 CSV 可能还没发布/取失败
            need.append("iv")
        if not need:
            continue
        ds = x["date"]
        print(f"   🔄 自愈 {ds}（缺 {'/'.join(need)}）")
        if "etf_opt" in need:
            eo = _etf_block(ds, qvix, idx)
            if eo:
                x["etf_opt"] = eo
        if "iv" in need:
            try:
                day = _date(*map(int, ds.split("-")))
                ivs = iv_block(cffex_options(ds.replace("-", "")),
                               cffex_futures(ds.replace("-", "")), day)
                if ivs:
                    x["iv"] = ivs
            except Exception as e:                      # noqa: BLE001
                print(f"      iv 自愈失败：{type(e).__name__} {str(e)[:50]}")
        ok = etf_complete(x, qvix, idx) and bool(x.get("iv"))
        fixed += ok
        still += not ok
    return fixed, still


def backfill_etf(store):
    """**只补历史缺失的 `etf_opt`**（创业板 / 科创50 ETF 期权 PCR + QVIX），
    不动 `varieties` / `pcr` / `iv` —— 与 `backfill_iv` 同思路，绝不因补数丢已有字段。

    ⚠️ 之所以单开通道：PCR 只能**逐日**请求交易所统计（接口按日期、无批量），
       256 天 ≈ 1~2 分钟；这个成本只该在首次回填时付一次，日常更新走 `fetch_day` 增量。

    ⚠️ **幂等判据 = `etf_complete()`**（完整性，而非「字段存在」）：某日 `etf_opt` 里每个品种
       都要有 `pcr_oi`，且「QVIX / 对照指数有值的那天」也要有对应字段 —— 否则重试。
       这样某个源临时失败（或当晚还没发布）不会被当成「已完成」而永远补不上。
    """
    daily = store["daily"]
    qvix = qvix_series()
    qv_days = {d for d, v in qvix.items() if v}
    print(f"QVIX 历史：{len(qvix)} 天（其中 {len(qv_days)} 天至少一个品种有值）")
    idx = index_close(daily[0]["date"], daily[-1]["date"]) if daily else {}
    print(f"对照指数：{ {c: len(v) for c, v in idx.items()} }")

    todo = [x for x in daily if not etf_complete(x, qvix, idx)]
    print(f"待补 ETF 期权情绪：{len(todo)} / {len(daily)} 天（已完整的跳过）")
    ok = fail = 0
    for i, x in enumerate(todo, 1):
        eo = _etf_block(x["date"], qvix, idx)
        if eo:
            x["etf_opt"] = eo
            ok += 1
        else:
            fail += 1
        if i % 40 == 0:
            print(f"  进度 {i}/{len(todo)}（有数据 {ok} / 空 {fail}）", flush=True)

    store["meta"]["built"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    store["meta"]["etf_opt_note"] = ETF_OPT_NOTE
    OUT.parent.mkdir(parents=True, exist_ok=True)
    json.dump(store, open(OUT, "w"), ensure_ascii=False, indent=1)
    print(f"✅ ETF 期权情绪补齐完成：有数据 {ok} 天 / 空 {fail} 天 → {OUT}")
    for x in reversed(daily):
        if (x.get("etf_opt") or {}).get("CYB"):
            for k in ETF_OPT:
                e = x["etf_opt"].get(k) or {}
                print(f"   {x['date']} {ETF_OPT[k]['name']}：PCR {e.get('pcr_oi')}"
                      f"｜QVIX {e.get('qvix')}")
            break
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--date", default="")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--backfill-iv", action="store_true",
                    help="只补历史缺失的 IV 结构指标，不动期货 / PCR 字段")
    ap.add_argument("--backfill-etf", action="store_true",
                    help="只补历史缺失的 ETF 期权情绪（创业板/科创50 PCR + QVIX），不动其他字段")
    args = ap.parse_args()

    data = load()
    if args.backfill_iv:                                  # 独立通道：不重建、不丢任何已有字段
        if not data.get("daily"):
            sys.exit(f"❌ {OUT} 无历史数据，请先正常取数：python get-data/fetch_basis.py --days 250")
        return backfill_iv(data)
    if args.backfill_etf:                                 # 同上，另一条独立通道
        if not data.get("daily"):
            sys.exit(f"❌ {OUT} 无历史数据，请先正常取数：python get-data/fetch_basis.py --days 250")
        return backfill_etf(data)

    store = {"meta": data["meta"], "daily": []} if args.rebuild else data

    if args.date:
        dates = [args.date]
    else:
        # 交易日历：起点随 --days **动态前推**（约 1.6 倍日历日 + 30 天余量，
        # 覆盖节假日与休市）；limit 给足，避免被固定起始日截断回溯深度。
        start = (datetime.now() - timedelta(days=int(args.days * 1.6) + 30)).strftime("%Y-%m-%d")
        cal = kline_or_local("sh000300", start, "2030-01-01", 1600, fresh=True)
        dates = [r["date"] for r in cal][-args.days:]

    done = {d["date"]: d for d in store["daily"]}
    todo = [d for d in dates if args.rebuild or d not in done]
    print(f"目标区间 {dates[0]} ~ {dates[-1]}（{len(dates)} 天）｜已有 {len(done)}｜待取 {len(todo)}")

    # 现货指数一次性取全区间（四品种 + 两张新图的对照指数）
    spots = {}
    for var, code in VARIETIES.items():
        spots[code] = {r["date"]: r["close"] for r in kline_or_local(code, dates[0], dates[-1], 400, fresh=True)}
    idx = index_close(dates[0], dates[-1])
    # QVIX 隐波指数一次取全历史（与 dates 区间无关，取到多少用多少）
    # ⚠️ 2026-12-01 起：QVIX 源站停更 → 走 `qvix_filled()`，缺口用**自算 ATM 隐波**补齐并校准。
    #    标的价格必须与期权同标的（588000 / 159915 的**ETF 收盘价**，不是指数）。
    etf_spot = {}
    for _k, _cfg in ATM_ETF.items():
        _sym = ("sh" if _cfg["market"] == "SH" else "sz") + _cfg["etf"]
        got = {}
        # ① 腾讯 K 线（更稳、无限流）→ ② 东财日K 兜底；两路都挂才降级
        try:
            got = {r["date"]: r["close"]
                   for r in kline_or_local(_sym, "2024-01-01", "2030-01-01", 400, fresh=True)}
        except Exception as _e1:                           # noqa: BLE001
            print(f"   ⚠️ {_cfg['name']} 标的价：腾讯 K 线失败（{type(_e1).__name__}）→ 试东财")
        if not got:
            _pre = "1." if _cfg["market"] == "SH" else "0."
            try:
                got = {r["date"]: r["close"]
                       for r in em_kline_amounts(f"{_pre}{_cfg['etf']}", limit=120, fqt=0)}
            except Exception as _e2:                       # noqa: BLE001 —— 辅助环节，失败即降级
                # ⚠️ push2his 限流会直接抛 ConnectionError；这里**绝不能**让它中断主取数
                #    （基差与 IV 才是主指标）。缺标的价 → 该品种自算跳过，缺口继续留空。
                print(f"   ⚠️ {_cfg['name']} 标的价两路都失败（{type(_e2).__name__}）"
                      f" → 该品种不做 ATM 自算，QVIX 缺口留空")
        etf_spot[_k] = got
    qvix, qvix_meta = qvix_filled(dates, etf_spot, prev_meta=(store.get("meta") or {}).get("qvix"))   # ⚠️ 传旧 meta：校准重叠不足时沿用旧系数
    store.setdefault("meta", {})["qvix"] = qvix_meta
    _keep = {k for k, d in (qvix_meta.get("diag") or {}).items() if d.get("kept_prev")}
    _nq = fill_qvix(store, qvix, qvix_meta.get("src_last", ""), keep_old_keys=_keep)   # ⚠️ 必须回填，否则已有日永远缺 qvix
    if _nq:
        print(f"   ✅ 回填 qvix 到已有交易日：{_nq} 处（此前只补了待取日）")

    ok = fail = 0
    for i, ds in enumerate(todo, 1):
        r = fetch_day(ds, spots, qvix, idx)
        if r:
            done[ds] = r
            ok += 1
        else:
            fail += 1
        if i % 25 == 0:
            print(f"  进度 {i}/{len(todo)}（成功 {ok} / 无数据 {fail}）")

    daily = [done[d] for d in sorted(done)]
    store["daily"] = daily

    # 🔄 末尾自愈：最近 5 天若 etf_opt / iv 不完整则重取一次（见 heal_recent 的说明）。
    #    ⚠️ 这是「昨天没发布的、今天补上」的机制 —— 日常跑第二遍就会自愈。
    healed, still = heal_recent(store, qvix, idx)
    if healed or still:
        print(f"🔄 末尾自愈：补上 {healed} 天｜仍不完整 {still} 天（源未发布或取数失败，下次再试）")

    store["meta"]["built"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    store["meta"]["iv_note"] = IV_NOTE
    store["meta"]["etf_opt_note"] = ETF_OPT_NOTE
    if daily:
        store["meta"]["range"] = [daily[0]["date"], daily[-1]["date"]]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    json.dump(store, open(OUT, "w"), ensure_ascii=False, indent=1)

    print(f"✅ 已写入 {OUT}：{len(daily)} 个交易日（本次成功 {ok} / 无数据 {fail}）")
    if daily:
        r = daily[-1]
        print(f"   最新 {r['date']}：")
        for v, x in r["varieties"].items():
            # ⚠️ 全部走 `_f()`：交割日 ann_pct 按设计为 None（见 _f 的说明）
            print(f"     {v} 现货 {x['spot']}｜{x['near']} {x['fut_close']}"
                  f"｜基差 {_f(x['basis'], '+')}"
                  f"｜年化 {_f(x['ann_pct'], '+')}%（剩 {x['days_left']} 天）")
        for v, p in r["pcr"].items():
            print(f"     期权 {v}（对应 {p['fut']}）PCR 持仓 {_f(p['pcr_oi'], '.3f')}"
                  f"｜成交 {_f(p['pcr_vol'], '.3f')}")
        for v, x in (r.get("iv") or {}).items():
            print(f"     IV {v}（{x['expiry']} DTE={x['dte']}）：ATM {x['atm_iv']}%"
                  f"｜认沽25Δ {x['put25_iv']}%｜认购25Δ {x['call25_iv']}%"
                  f"｜skew {_f(x['rr'], '+')}pt")
        for k, e in (r.get("etf_opt") or {}).items():
            print(f"     ETF期权 {ETF_OPT[k]['name']}（{ETF_OPT[k]['etf']}）："
                  f"PCR {_f(e.get('pcr_oi'), '.3f')}｜QVIX {_f(e.get('qvix'), '.2f')}%"
                  f"｜{ETF_OPT[k]['index_name']} {e.get('index_close')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

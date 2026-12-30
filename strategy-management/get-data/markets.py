# -*- coding: utf-8 -*-
"""
get-data/markets.py
===================
泛化的「每日面板」构建器：同一套逻辑，支持任意
(股指期货品种, 股指期权品种, 指数, 全收益指数) 组合。

为什么需要它
------------
`build_panel.py` 原本把中证1000（IM/MO/000852）写死在代码里。但中金所的每日行情文件
**同时包含 IC/IF/IH/IM 四个期货与 IO/MO/HO 三个期权**，只要把「品种」参数化，
就能零成本得到沪深300、上证50 等市场的数据，用于：

  · 跨市场复现检验（同一策略逻辑换标的）
  · 多品种横向对比
  · 组合层面的分散化研究

列名约定
--------
每个市场产出**两套列名**：

1. **品种前缀列**（如 `im_q1_close`、`basis_q1_ann`）—— 保留原始品种信息
2. **通用列**（`fut_close`、`basis`、`basis_adj_ann`、`iv_ratio` ...）—— 指向"该市场的
   主力信号合约"（默认季月1，即 IM02/IF02 口径）

策略配置一律引用**通用列**，因此同一份 `config.json` 可以直接换市场跑。

用法
----
    from markets import MARKETS, build_market_panel
    panel = build_market_panel(MARKETS["hs300"])
"""

from __future__ import annotations

import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cffex_rtj  # noqa: E402

#: 两融（akshare）请求的 socket 级超时。akshare 自身不传 timeout，
#: 代理抖动时会挂死整个巡检 —— 见 build_margin 里的说明。
MARGIN_TIMEOUT_S = 30
import dividend as dv  # noqa: E402
import index_quote  # noqa: E402
import iv_surface  # noqa: E402
from common import DATA_DIR, MARKET_CACHE, third_friday  # noqa: E402

CONTRACT_COLS = ["front", "next", "q1", "q2"]   # 当月 / 下月 / 季月1 / 季月2
SIGNAL_KEY = "q1"                                # 「02 当季连续」= 季月1
DAYS_PER_YEAR = 365.0


# ==========================================================================
# 市场定义
# ==========================================================================
@dataclass(frozen=True)
class Market:
    key: str              # 内部标识
    name: str             # 中文名
    futures: str          # 期货品种代码：IM / IC / IF / IH（**空串 = 无对应股指期货**）
    options: str          # 期权品种代码：MO / IO / HO（**空串 = 无对应股指期权**）
    index_symbol: str     # 新浪行情代码：指数 sh000852 ...；标的是 ETF 时填 ETF 代码
    index_code: str       # 中证/国证指数代码：000852 ...
    tr_symbol: str        # 全收益指数代码：H00852 ...（无期货时留空，因为不需要分红还原）
    has_options: bool = True
    etf: str = ""         # 对应 ETF 代码（用于「换手率 / 成交活跃度」代理）
    panel_name: str = ""  # 面板文件名覆盖（留空则用 panel_<key>.csv）
    is_etf: bool = False  # 标的本身是 ETF（无对应指数行情时的兜底方案）
    #: **可选**的第二只 ETF（跟踪同一指数）。用于：
    #:   ① **折溢价**因子 —— `etf2_close / index_close`（指数不可直接交易，
    #:      折溢价只能从 ETF 现价与指数收盘的比值观察；单一 ETF 会混淆
    #:      「该 ETF 自身的申赎摩擦」与「市场整体情绪」）；
    #:   ② 与主 ETF 的成交额差异 → 交叉验证换手率代理的稳健性。
    #: 并入面板时列名统一加 `etf2_` 前缀（`etf2_close` / `etf2_activity` / …）。
    #: ⚠️ 默认 None → 对其它市场**零影响**。
    etf_extra: str = ""

    @property
    def fd_prefix(self) -> str:
        return self.futures.lower()

    @property
    def has_futures(self) -> bool:
        """是否有对应股指期货。无期货 → 无基差、无分红还原、无隐波曲面。"""
        return bool(self.futures)

    @property
    def panel_file(self) -> str:
        """面板文件名。中证1000 沿用历史命名 panel.csv，其余用 panel_<key>.csv。"""
        return self.panel_name or f"panel_{self.key}.csv"


MARKETS: dict[str, Market] = {
    # a1000 沿用历史文件名 panel.csv（既有策略配置与 build_panel.py 都引用它）
    "a1000": Market("a1000", "中证1000", "IM", "MO", "sh000852", "000852", "H00852",
                    etf="512100", panel_name="panel.csv"),
    # 沪深300：期货 IF + 期权 IO。换手率代理用沪深300ETF(510300，规模最大)，
    #         另并入易方达沪深300ETF(510310) 作**第二只跟踪同一指数的 ETF**
    #         （etf2_* 列）→ 支持「折溢价」因子与换手代理的交叉验证。
    "hs300": Market("hs300", "沪深300", "IF", "IO", "sh000300", "000300", "H00300",
                    etf="510300", etf_extra="510310"),
    # 上证50：期货 IH + 期权 HO。换手率代理用华夏上证50ETF(510050，规模最大)，
    #         另并入易方达上证50ETF(510100，场内简称 SZ50ETF) 作**第二只跟踪同一指数的 ETF**
    #         （etf2_* 列）→ 支持「折溢价」因子与换手代理的交叉验证。
    #         ⚠️ 510100 成立 2019-09-06 → etf2_* 列自那时起才有值。
    "sse50": Market("sse50", "上证50", "IH", "HO", "sh000016", "000016", "H00016",
                    etf="510050", etf_extra="510100"),
    # 中证500 无对应股指期权，只能做基差类信号。
    #         换手率代理用南方中证500ETF(510500，规模最大)，
    #         另并入易方达中证500ETF(510580) 作**第二只跟踪同一指数的 ETF**
    #         （etf2_* 列）→ 支持「折溢价」因子与换手代理的交叉验证。
    "csi500": Market("csi500", "中证500", "IC", "", "sh000905", "000905", "H00905",
                     has_options=False, etf="510500", etf_extra="510580"),
    # ---- 以下三个市场既无股指期货、也无股指期权（中金所只挂 IM/IC/IF/IH + MO/IO/HO）----
    # 科创50：有指数行情；换手率代理用科创50ETF(588000)，
    #         另并入易方达科创50ETF(588080) 作**第二只跟踪同一指数的 ETF**
    #         （etf2_* 列）→ 支持「折溢价」因子与换手代理的交叉验证。
    "kc50": Market("kc50", "科创50", "", "", "sh000688", "000688", "",
                   has_options=False, etf="588000", etf_extra="588080"),
    # 创业板指：有指数行情；换手率代理用创业板ETF(159915)
    "cyb": Market("cyb", "创业板指", "", "", "sz399006", "399006", "",
                  has_options=False, etf="159915"),
    # 中证2000：**指数行情在本机所有数据源均不可得**（2023-08 才发布，免费源覆盖不全），
    #           故以中证2000ETF(563300) 的行情作为标的（is_etf=True）；
    #           换手率代理另取中证2000ETF(159531)，保持两个信号来源相互独立。
    "zz2000": Market("zz2000", "中证2000", "", "", "sh563300", "932000", "",
                     has_options=False, etf="159531", is_etf=True),
    # 国证2000：同为微盘指数，但**指数行情自 2014-03 起可得**（中证2000 指数取不到、ETF 仅 3 年）。
    #          → **作为中证2000 的长历史代理**（同微盘风格，用于因子资格的长史检验与迁移检验）。
    #          换手率代理用国证2000ETF(159628，2022-07 起)。
    "gz2000": Market("gz2000", "国证2000", "", "", "sz399303", "399303", "",
                     has_options=False, etf="159628"),
}


# ==========================================================================
# ETF 成交活跃度（指数「换手率」的可得代理）
# ==========================================================================
def build_etf(symbol: str, *, force: bool = False) -> pd.DataFrame:
    """
    对应 ETF 的日度成交数据（作为指数「换手率」「成交量」的可得代理）。

    数据源优先级：
      1. 东财 `fund_etf_hist_em` —— 直接提供**换手率**
      2. 新浪 `fund_etf_hist_sina` —— 提供成交量/成交额（无换手率），
         此时用「成交额相对 20 日均值的倍数」作为**成交活跃度代理**

    说明：指数本身没有公开的日度「换手率」（需要自由流通股本），
    因此这里用对应 ETF 的口径代理，**属于代理变量，使用方需标注这一局限**。

    ⚠️ `force=True` 时**强制重新拉取**（默认 False 走缓存）。
    这是「更新数据」流程必需的：ETF 缓存若只取一次，`etf_activity` 会停在
    首次获取日、之后每天都是 NaN，信号随之失效。

    ⚠️⚠️ **三个必须守住的点**（都曾踩坑）：
      1. **起始日不能写死**。东财接口按 `start_date` 返回，若写 20140101，
         2005 年上市的 510050 会被截到 2014 年 —— 每次 `force` 刷新都
         **覆盖掉更长的历史**。这里用 20000101（早于所有相关 ETF 的成立日）。
      2. **force 刷新时与旧缓存取并集**。任何数据源都可能临时只返回部分历史，
         直接用新数据覆盖缓存会造成**静默的历史丢失**（进而改变长历史检验）。
      3. ★ **回退源的「0」不是数据，是缺失** —— 并集时**绝不能让它覆盖旧有效值**。
         新浪回退实测会把个别交易日的 `etf_volume`/`etf_amount` 返回成 **0**
         （159915 有 4 天，东财同期给出的是 12~50 亿的真实成交额）。
         若让 0 生效：`etf_activity = amount / 20日均值` 被压成 0，且 20 日均值又
         连带压低**其后约 19 天** → 换手率分位整体漂移 → **信号改变**
         （实测 2025-06-09 的 `turnover_pct300` 由 0.70667 掉到恰好 0.70000，
         越过严格 `> 0.7` 的判定 → BUY 事件从 06-09 挪到 06-10）。
         处置：先把 ≤0 视作「源未提供」置 NaN，再按列「**新有效值优先、否则回填旧值**」。
    """
    cache = MARKET_CACHE / f"etf_{symbol}.csv"
    old = None
    if cache.exists():
        try:
            old = pd.read_csv(cache)
        except Exception:  # noqa: BLE001
            old = None
        if old is not None and len(old) > 100 and not force:
            return old

    import akshare as ak

    df = None
    # 优先东财（有换手率）
    try:
        raw = ak.fund_etf_hist_em(symbol=symbol, period="daily", start_date="20000101",
                                  end_date=pd.Timestamp.today().strftime("%Y%m%d"), adjust="")
        df = raw.rename(columns={"日期": "date", "换手率": "etf_turnover",
                                 "成交量": "etf_volume", "成交额": "etf_amount",
                                 "收盘": "etf_close"})
        df["source"] = "eastmoney"
    except Exception as e:  # noqa: BLE001
        print(f"  [info] 东财 ETF 接口不可用（{type(e).__name__}），回退新浪")

    # 回退新浪
    if df is None:
        sym = symbol if symbol.startswith(("sh", "sz")) else ("sh" + symbol if symbol.startswith("5") else "sz" + symbol)
        raw = ak.fund_etf_hist_sina(symbol=sym)
        df = raw.rename(columns={"volume": "etf_volume", "amount": "etf_amount",
                                 "close": "etf_close"})
        df["etf_turnover"] = np.nan          # 新浪不提供换手率
        df["source"] = "sina"

    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    keep = [c for c in ["date", "etf_turnover", "etf_volume", "etf_amount", "etf_close", "source"]
            if c in df.columns]
    df = df[keep].sort_values("date").drop_duplicates("date").reset_index(drop=True)

    # ---- 无效值视为「源未提供」 ----
    # ⚠️ 见 docstring 第 3 点：回退源会把缺失日返回成 0，而 0 会覆盖有效历史。
    #    成交量/成交额/换手率/收盘价在真实交易日**不可能为 0**，一律置 NaN。
    INVALID_AS_NAN = ("etf_turnover", "etf_volume", "etf_amount", "etf_close")
    for c in INVALID_AS_NAN:
        if c in df.columns:
            s = pd.to_numeric(df[c], errors="coerce")
            df[c] = s.where(s > 0)

    # ---- 与旧缓存取并集（新值优先，但**无效值不覆盖**） ----
    if old is not None and len(old):
        old2 = old.copy()
        old2["date"] = pd.to_datetime(old2["date"]).dt.strftime("%Y-%m-%d")
        for c in df.columns:
            if c not in old2.columns:
                old2[c] = np.nan
        old2 = old2[df.columns].drop_duplicates("date", keep="last")
        # ★ 旧缓存里的 0 同样是「缺失」——若只把新数据的 0 置 NaN，
        #   combine_first 会从旧缓存把那个 0 **原样搬回来**，等于白改
        #   （且日志会误报为「已由旧缓存回填」）。实测 512100 的 `etf_turnover`
        #   在 2016-12~2018-08 有 39 天为 0，且同期 volume>0 → 确认是缺失。
        for c in INVALID_AS_NAN:
            if c in old2.columns:
                s = pd.to_numeric(old2[c], errors="coerce")
                old2[c] = s.where(s > 0)

        new_i = df.set_index("date")
        old_i = old2.set_index("date")
        # combine_first：新值非空处取新值，新值缺失处回填旧值（日期取并集）
        merged = new_i.combine_first(old_i).reset_index()
        merged = merged.sort_values("date", kind="stable").reset_index(drop=True)

        added = len(merged) - len(df)
        # 统计「新源无效、由旧缓存有效值救回」的单元格数 —— 这是最该被看见的静默风险
        saved = 0
        for c in INVALID_AS_NAN:
            if c in new_i.columns and c in old_i.columns:
                saved += int((new_i[c].isna() & old_i[c].notna()).sum())
        if added > 0 or saved > 0:
            msg = f"  [info] ETF {symbol}：新数据 {len(df)} 行"
            if added > 0:
                msg += f"，与旧缓存合并后 {len(merged)} 行（补回 {added} 行）"
            if saved > 0:
                msg += f"；⚠️ 新源有 {saved} 个无效值（0/缺失）由旧缓存有效值救回"
            print(msg)
        df = merged
        # 换手率列：新浪不提供，并入东财旧值后标注为双源
        if "source" in df.columns and df["etf_turnover"].notna().any():
            df["source"] = df["source"].replace("sina", "sina+eastmoney")

    # ---- ★ 换手率异常值检测（2026-10-20 新增）----
    # 隐含份额 = volume / (turnover/100)，对同一只 ETF **应基本恒定**（份额变化慢）。
    # 用它做「内部一致性校验」：若某日隐含份额相对**附近日中位**偏离 > 2 倍或 < 0.5 倍，
    # 说明该日 `etf_turnover` 或 `etf_volume` 有一个是错的（多源拼接时的单位/口径混用）。
    #
    # 实测（2026-10-20）：510300 全历史 3495 个有效日中**只有 1 天**异常 ——
    # 2026-10-16：成交额从 66.6 亿暴增到 160.9 亿、`etf_volume` 37.99 亿股，
    # 而 `etf_turnover` 反而由 6.19% **跌到 2.57%**（隐含份额 1478 亿 vs 常态 255 亿）。
    # 换手率应与成交额同向，故 2.57 是错值；按成交量/常态份额应为 **约 14.9%**。
    #
    # 处置：把该日换手率**置 NaN**（当作「源未提供」），随后由下面的兜底逻辑按
    # 成交量/常态份额重算 —— 不猜、不留错值，且**不改动其它任何一天**。
    if "etf_volume" in df.columns and df["etf_turnover"].notna().any():
        _vol = pd.to_numeric(df["etf_volume"], errors="coerce")
        _tov = pd.to_numeric(df["etf_turnover"], errors="coerce")
        _ok = _tov.notna() & (_tov > 0) & _vol.notna() & (_vol > 0)
        if int(_ok.sum()) >= 60:
            _imp = (_vol / (_tov / 100.0)).where(_ok)
            # ★ 参照 = 「当日之前」20 个有效日的中位（shift(1) 排除当日）
            #   不用 center=True：那会看未来数据 → 同一日期在不同时间跑出不同结果（不确定）。
            _ref = _imp.shift(1).rolling(20, min_periods=10).median()
            _ratio = _imp / _ref
            _bad = _ok & _ref.notna() & ((_ratio > 2.0) | (_ratio < 0.5))
            if bool(_bad.any()):
                _dates = list(df.loc[_bad, "date"])
                df.loc[_bad, "etf_turnover"] = np.nan
                print(f"  [warn] ETF {symbol}：{int(_bad.sum())} 天换手率与成交量不自洽"
                      f"（隐含份额偏离中位 >2x），已置空待重算：{_dates[-3:]}")

    # ---- ★ 换手率兜底：东财不可用时用「成交量 / 隐含份额」反算（2026-10-20 新增）----
    # 背景：东财 `push2his`/`push2` 域被代理整体拒（直连也拒），回退新浪**没有换手率**。
    #       而 `panic-ivr-turnover-hs300` 的买入腿是 **AND**：
    #       `iv_skew_p90 > 0.65 AND etf_turnover_p120 > 0.5` —— 换手率缺数 ⇒ **永远不买**。
    #
    # 原理：ETF 换手率 = 当日成交量 / 总份额 × 100。份额的日间变动远小于成交量，
    #       故可用**历史有效日反推出的隐含份额**（volume / turnover×100）的中位数近似当日份额。
    #
    # 质量（样本外实测，见 `probe/JUDGEMENTS.md` J21）：
    #   · 换手率绝对值相对误差：中位 0.04~0.16%
    #   · **120 日分位差：中位 0.0000、P90 0.0083**（分位才是策略真正用的量）
    #   · 阈值 0.5 处判定翻转率：510300 0.48% / 510050 0.22%（≈ 每 200 天 1 次）
    #   → 分位几乎不受影响，可安全兜底。
    #
    # ⚠️ 三条纪律：
    #   1. **只用「当日之前」的有效值**反推份额 → 无前视。
    #   2. **份额必须稳定**：离散度用 **MAD/中位**（不用 std —— 单点异常值会把 std 拉到
    #      84%，从而把整只 ETF 的兜底全挡住）。MAD/中位 > 10% 才跳过。
    #   3. **只补缺失日**，已有东财值的日子**一个字节都不动** → 历史口径不变、回归零差异。
    #      补出来的行用 `etf_turnover_derived=True` 标记，便于事后审计。
    if "etf_volume" in df.columns:
        df["etf_turnover_derived"] = False
        has = (df["etf_turnover"].notna() & (df["etf_turnover"] > 0)
               & df["etf_volume"].notna() & (df["etf_volume"] > 0))
        miss = (df["etf_turnover"].isna()
                & df["etf_volume"].notna() & (df["etf_volume"] > 0))
        if int(has.sum()) >= 60 and bool(miss.any()):
            idx = np.flatnonzero(has.to_numpy())
            filled = 0
            for j in np.flatnonzero(miss.to_numpy()):
                prev = idx[idx < j][-20:]          # ★ 严格早于当日
                if len(prev) < 10:
                    continue
                imp = (df.loc[prev, "etf_volume"].to_numpy()
                       / (df.loc[prev, "etf_turnover"].to_numpy() / 100.0))
                imp = imp[np.isfinite(imp) & (imp > 0)]
                if len(imp) < 10:
                    continue
                share = float(np.median(imp))
                if not np.isfinite(share) or share <= 0:
                    continue
                # ★ 稳健离散度（MAD/中位）：对单点异常值不敏感
                mad = float(np.median(np.abs(imp - share))) / share
                if not np.isfinite(mad) or mad > 0.10:   # 份额真在动 → 宁可不补
                    continue
                df.loc[j, "etf_turnover"] = df.loc[j, "etf_volume"] / share * 100.0
                df.loc[j, "etf_turnover_derived"] = True
                filled += 1
            if filled:
                print(f"  [info] ETF {symbol}：{filled} 个缺数日由「成交量/隐含份额」反算回填"
                      f"（该 ETF 换手率不可用时的兜底，已标 derived）")

    # 成交活跃度代理：成交额 / 过去 20 日均值
    if "etf_amount" in df.columns:
        ma = df["etf_amount"].rolling(20, min_periods=10).mean()
        df["etf_activity"] = df["etf_amount"] / ma.replace(0, np.nan)
    if df["etf_turnover"].notna().any():
        ma2 = df["etf_turnover"].rolling(20, min_periods=10).mean()
        df["etf_turnover_ratio"] = df["etf_turnover"] / ma2.replace(0, np.nan)
    else:
        df["etf_turnover_ratio"] = df["etf_activity"]

    df.to_csv(cache, index=False)
    return df


# ==========================================================================
# 两融（融券余额 / 融资余额）—— 交易所层面的日度数据
# ==========================================================================
def _call_with_timeout(fn, timeout_s: float, label: str):
    """在 daemon 线程里跑 `fn`，超过 `timeout_s` 就抛 TimeoutError。

    用于**无法被 socket 超时中断**的第三方调用（如 akshare 的 requests 请求）：
    `socket.setdefaulttimeout` 对它无效（urllib3 会 `settimeout(None)` 覆盖），
    唯一可靠的中断方式是从外层放弃等待。

    ⚠️ 用 daemon 线程而非 `ThreadPoolExecutor`：后者是非 daemon 线程，
    超时后进程退出时仍会被 atexit join 住 —— 等于没修。
    放弃等待后底层线程可能仍卡在 read()，但它是 daemon，不阻塞退出。
    """
    import queue as _q
    import threading as _th

    box: "_q.Queue" = _q.Queue(maxsize=1)

    def _run():
        try:
            box.put((True, fn()))
        except BaseException as exc:  # noqa: BLE001 —— 原样带回主线程再抛
            box.put((False, exc))

    _th.Thread(target=_run, name=f"timeout:{label}", daemon=True).start()
    try:
        ok, payload = box.get(timeout=timeout_s)
    except _q.Empty:
        raise TimeoutError(f"{label} 超过 {timeout_s}s 未返回（底层请求可能挂在读上）")
    if not ok:
        raise payload
    return payload


def build_margin(exchange: str = "sse", *, force: bool = False) -> pd.DataFrame:
    """
    交易所层面的融资融券日度数据。

    ⚠️ 这是**全市场（上交所）加总**，不是指数成分股口径 —— 属于**代理变量**，
    使用方需标注这一局限（与 `etf_activity` 同一个性质）。

    为什么放在 markets.py 而不是 probe_panel.py
    --------------------------------------------
    两融是**市场层面的结构性数据**，与 ETF 成交数据同级；正式策略（如
    `panic-rsi-sse50` v2.0.0 的「空头拥挤」腿）也需要它。
    按三层架构「取数只在 `get-data/`」，它必须由市场面板提供。
    （历史上只在探针层补，是因为早期没有策略用到；2026-10-17 上移。）

    ⚠️ **`force=True` 必须与 `刷新数据` 一起用**：本数据源**发布有滞后**
    （实测：面板已到 2026-10-16 时，当日可取的最新两融只到 2026-10-15），
    缓存若长期不刷新会**停在旧日期** → 面板末日 margin 为 NaN →
    依赖它的规则静默失效（v2.0.0 的「空头拥挤」腿会退化成只有「深跌」腿）。

    数据源：akshare `stock_margin_sse`（上交所），自 **2018-07-10** 起有值。
    """
    cache = MARKET_CACHE / f"margin_{exchange}.csv"
    old = None
    if cache.exists():
        try:
            old = pd.read_csv(cache)
            if len(old) <= 100:
                old = None
            elif not force:
                return old
        except Exception:  # noqa: BLE001
            old = None

    import akshare as ak

    # ★★ akshare 的请求**不带 timeout**，代理一抖动就会无限挂起（2026-12-04 实测）★★
    # 现场：`python -c "markets.build_market_panel(...)"` 卡在
    #   akshare/stock_feature/stock_margin_sse.py:99 → requests.get → urlopen 的 read()
    # 用 faulthandler 抓栈确认；同一次巡检里 hs300/cyb/a1000 都卡在同一行。
    #
    # ⚠️ 2026-12-05 复核：**`socket.setdefaulttimeout` 对 requests 无效** ——
    #   urllib3 建连后会 `sock.settimeout(self.timeout)`，timeout=None 时即
    #   `settimeout(None)`（无超时），把默认值覆盖掉。实测同一处连续挂死两次
    #   （sample 抓到 `_ssl__SSLSocket_do_handshake_impl → ssl3_read_bytes`，
    #   连接停在本地代理 127.0.0.1:*→proxy，8~10 分钟不返回）。
    # 处置：真正的中断只能来自**外层**，用 daemon 线程 + 队列硬超时；
    #   超时后线程留在后台（daemon，不阻塞进程退出），主流程走旧缓存回退 ——
    #   宁可两融缺一天，也不能让整个巡检挂死。
    def _call_margin():
        if exchange == "sse":
            r = ak.stock_margin_sse(start_date="20140101",
                                    end_date=pd.Timestamp.today().strftime("%Y%m%d"))
            return r, {"信用交易日期": "date", "融券余量金额": "margin_short",
                       "融资余额": "margin_long", "融券卖出量": "margin_short_vol"}
        return ak.stock_margin_szse(date=pd.Timestamp.today().strftime("%Y%m%d")), {}

    _prev_to = socket.getdefaulttimeout()
    socket.setdefaulttimeout(MARGIN_TIMEOUT_S)
    try:
        raw, ren = _call_with_timeout(_call_margin, MARGIN_TIMEOUT_S, "两融 " + exchange)
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] 两融 {exchange} 获取失败（{type(e).__name__}: {e}），沿用旧缓存")
        if old is not None and len(old):
            return old
        raise
    finally:
        socket.setdefaulttimeout(_prev_to)

    df = raw.rename(columns=ren)
    if "date" not in df.columns:
        raise RuntimeError(f"两融数据列名未匹配：{raw.columns.tolist()}")
    df["date"] = pd.to_datetime(df["date"].astype(str)).dt.strftime("%Y-%m-%d")
    keep = [c for c in ["date", "margin_short", "margin_long", "margin_short_vol"]
            if c in df.columns]
    df = df[keep].sort_values("date").drop_duplicates("date").reset_index(drop=True)

    # ★★ 与旧缓存**取并集**（2026-10-17 实测踩坑）★★
    # 本接口**每次只返回最近 2000 行**（约 8 年）：force 刷新后
    # 起始日会从 2018-07-10 悄悄后退到 2018-07-16（**丢掉最早 4 天**）。
    # 这正是数据层铁律 #2「force 刷新必须与旧缓存取并集」描述的情形 ——
    # 否则每次刷新都会静默削掉一段历史。处置：按日期并集，**新值优先**。
    if old is not None and len(old):
        old2 = old.copy()
        old2["date"] = pd.to_datetime(old2["date"].astype(str)).dt.strftime("%Y-%m-%d")
        for c in df.columns:
            if c not in old2.columns:
                old2[c] = np.nan
        old2 = old2[df.columns].drop_duplicates("date", keep="last")
        merged = (df.set_index("date").combine_first(old2.set_index("date"))
                  .reset_index().sort_values("date", kind="stable").reset_index(drop=True))
        added = len(merged) - len(df)
        if added:
            print(f"  [info] 两融 {exchange}：新数据 {len(df)} 行，"
                  f"与旧缓存并集后 {len(merged)} 行（补回 {added} 行被源截断的历史）")
        df = merged

    try:
        df.to_csv(cache, index=False)
    except Exception:  # noqa: BLE001
        pass
    return df


# ==========================================================================
# 期货连续合约
# ==========================================================================
def _classify(months: list[str]) -> dict[str, str] | None:
    """把某日的合约月份列表映射到 front/next/q1/q2。"""
    if len(months) < 4:
        return None
    ms = sorted(months)
    front, nxt = ms[0], ms[1]
    quarters = [m for m in ms if int(m[2:]) in (3, 6, 9, 12) and m not in (front, nxt)]
    if len(quarters) < 2:
        return {"front": front, "next": nxt, "q1": ms[2], "q2": ms[3]}
    return {"front": front, "next": nxt, "q1": quarters[0], "q2": quarters[1]}


def build_continuous(market: Market, dates: list[str] | None = None) -> pd.DataFrame:
    """组装某品种的四个挂牌合约序列（当月/下月/季月1/季月2）。"""
    dates = dates or cffex_rtj.available_dates()
    p = market.futures
    pre = market.fd_prefix
    rows = []
    for d in dates:
        fut, _ = cffex_rtj.parse_day(d)
        if not len(fut):
            continue
        sub = fut[fut["product"] == p]
        if not len(sub):
            continue
        mapping = _classify(list(sub["month"]))
        if mapping is None:
            continue
        rec = {"date": d}
        for key, mon in mapping.items():
            g = sub[sub["month"] == mon]
            if not len(g):
                continue
            r = g.iloc[0]
            rec[f"{pre}_{key}_code"] = r["code"]
            rec[f"{pre}_{key}_close"] = r["close"]
            rec[f"{pre}_{key}_settle"] = r["settle"]
            rec[f"{pre}_{key}_oi"] = r["open_interest"]
            rec[f"{pre}_{key}_volume"] = r["volume"]
        rows.append(rec)
    return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)


# ==========================================================================
# 隐波曲面
# ==========================================================================
def build_iv(market: Market, close_map: dict, *, rebuild: bool = False) -> pd.DataFrame:
    """构建某品种期权的隐波曲面采样序列。"""
    if not market.has_options:
        return pd.DataFrame(columns=["date"])
    cache = DATA_DIR / f"iv_daily_{market.options.lower()}.csv"
    dates = cffex_rtj.available_dates()

    if cache.exists() and not rebuild:
        done = set(pd.read_csv(cache, usecols=["date"])["date"].astype(str))
    else:
        done = set()

    todo = [d for d in dates if d not in done and d in close_map]
    if not todo and cache.exists():
        print(f"  {market.name} 隐波曲面：全部命中缓存")
        return pd.read_csv(cache)
    if todo:
        print(f"  {market.name} 隐波曲面：{len(todo)} 个交易日待计算（已完成 {len(done)}）")

    inputs = []
    for d in todo:
        _, opt = cffex_rtj.parse_day(d)
        if not len(opt):
            continue
        g = opt[opt["product"] == market.options]
        if not len(g):
            continue
        inputs.append({"date": d, "S": close_map[d], "options": g})

    t0 = time.time()
    new = iv_surface.build_history(pd.DataFrame(inputs),
                                   snapshot_path=DATA_DIR / f"iv_smile_{market.options.lower()}.csv"
                                   ) if inputs else pd.DataFrame()
    if len(new):
        print(f"  {market.name} 隐波曲面完成，用时 {time.time() - t0:.1f}s")

    if cache.exists():
        old = pd.read_csv(cache)
        out = pd.concat([old, new], ignore_index=True)
    else:
        out = new
    out = out.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    out.to_csv(cache, index=False)
    return out


# ==========================================================================
# 到期日 / 分红 / 基差派生
# ==========================================================================
def add_expiry_and_dividend(panel: pd.DataFrame, prof: pd.DataFrame, pre: str) -> pd.DataFrame:
    """
    为每个合约补：到期日、剩余自然日、预期分红点位、年化（分红调整）基差率。
    """
    panel = panel.copy()
    expiries: dict[str, pd.Timestamp] = {}
    rows_days, rows_div = [], []

    for _, r in panel.iterrows():
        d = pd.Timestamp(r["date"])
        rec_days, rec_div = {}, {}
        for key in CONTRACT_COLS:
            code = r.get(f"{pre}_{key}_code")
            if not isinstance(code, str) or len(code) < 6:
                rec_days[key], rec_div[key] = np.nan, np.nan
                continue
            exp = expiries.get(code)
            if exp is None:
                y, mo = int("20" + code[2:4]), int(code[4:6])
                exp = third_friday(y, mo)
                expiries[code] = exp
            days = max((exp - d).days, 0)
            rec_days[key] = days
            rec_div[key] = 0.0 if days == 0 else dv.expected_dividend_points(
                prof, d, exp, float(r["index_close"])
            )
        rows_days.append(rec_days)
        rows_div.append(rec_div)

    for key in CONTRACT_COLS:
        panel[f"{pre}_{key}_days"] = [x[key] for x in rows_days]
        panel[f"{pre}_{key}_div"] = [x[key] for x in rows_div]
        basis = panel.get(f"basis_{key}")
        if basis is None:
            continue
        days = panel[f"{pre}_{key}_days"]
        divr = panel[f"{pre}_{key}_div"] / panel["index_close"]
        scale = DAYS_PER_YEAR / days.clip(lower=1)
        panel[f"basis_{key}_ann"] = basis * scale
        panel[f"basis_{key}_adj"] = basis + divr
        panel[f"basis_{key}_adj_ann"] = panel[f"basis_{key}_adj"] * scale
    return panel


# ==========================================================================
# 主流程
# ==========================================================================
def _long_panel_name(market: "Market") -> str:
    """长历史面板文件名：一律 `panel_<key>_long.csv`。

    ⚠️ 不能由 `market.panel_file` 派生 —— 中证1000 沿用的是历史名 `panel.csv`，
    派生会得到含混的 `panel_long.csv`；这里固定带上市场 key，便于一眼看出是哪个市场。
    """
    return f"panel_{market.key}_long.csv"


def build_market_panel(market: Market, *, rebuild_iv: bool = False,
                       force_data: bool = False, write: bool = True,
                       verbose: bool = True, long_history: bool = False) -> pd.DataFrame:
    """
    构建某个市场的完整面板（同时含品种前缀列与通用列）。

    `force_data=True` 时**强制重取指数与 ETF 缓存**（默认 False 走缓存）。
    策略的 `refresh.py` 应传 True，否则 ETF 代理列会停在首次获取日。

    `long_history=True` —— ★ 「长历史面板」（2026-10-17 新增）
    ----------------------------------------------------------
    默认行为是**指数 ⋈ 股指期货（inner join）**，所以面板起点 = 期货合约的起点。
    这对**有期货的市场**意味着：任何不含期货信息的因子（指数行情、ETF 换手/活跃度、
    两融…）也被强行限制在期货的历史里。

    ⚠️ 中证1000 是这个副作用最严重的市场：**IM 期货 2022-07-22 才上市**，
    于是 `panel.csv` 只有 1024 行 —— 委托区间（2023-04-26 起）之前只剩 **185 天**，
    扣掉分位预热后「区间外验证」实际上不可行（这正是旧探针 REPORT 里
    「样本最短、无法区间外验证」的由来）。

    但**指数本身自 2014-10-17 起就有行情、跟踪它的 ETF(512100) 自 2016-11-04 起有换手率**。
    把合并方式从 inner 换成 **left（以指数为主表）**，期货/IV 列在其上市前留空，
    这些非衍生品因子立刻获得 **~6.5 年真实区间外样本**。

    产出文件名加 `_long` 后缀（如 `panel_a1000_long.csv`），**不覆盖**默认面板，
    因此对已有策略（`panic-basis-a1000` 用 `panel.csv`）**零影响**。
    """
    long_history = bool(long_history)
    pre = market.fd_prefix

    if verbose:
        src = "ETF 行情（标的即 ETF）" if market.is_etf else "价格指数"
        print(f"[1/5] {market.name}：拉取{src} {market.index_symbol} …")
    idx_raw = index_quote.index_daily(market.index_symbol, force=force_data)

    idx = idx_raw.rename(columns={"close": "index_close", "open": "index_open",
                                  "high": "index_high", "low": "index_low",
                                  "volume": "index_volume"})
    idx["date"] = idx["date"].dt.strftime("%Y-%m-%d")
    idx["index_ret"] = idx["index_close"].pct_change()

    if market.has_futures:
        if verbose:
            print(f"[2/5] {market.name}：测算分红点位（全收益 {market.tr_symbol}）…")
        tr = dv.total_return_index(market.tr_symbol)
        prof = dv.load_profile(idx_raw[["date", "close"]], tr, symbol=market.tr_symbol)

        if verbose:
            print(f"[3/5] {market.name}：组装 {market.futures} 连续合约 …")
        cont = build_continuous(market)

        if verbose:
            print(f"[4/5] {market.name}：构建隐波曲面 …")
        close_map = {d.strftime("%Y-%m-%d"): c for d, c in zip(idx_raw["date"], idx_raw["close"])}
        iv = build_iv(market, close_map, rebuild=rebuild_iv)

        if verbose:
            print(f"[5/5] {market.name}：合并并派生基差口径 …"
                  + ("（长历史：以指数为主表 left join 期货）" if long_history else ""))
        # ★ 默认 inner（面板起点 = 期货起点）；long_history 时改 left（面板起点 = 指数起点），
        #   期货/IV 列在其上市前为 NaN —— 见函数 docstring「长历史面板」。
        panel = idx.merge(cont, on="date", how="left" if long_history else "inner")
        if len(iv):
            panel = panel.merge(iv, on="date", how="left")
        else:
            panel["iv_ratio"] = np.nan
            panel["iv_put_15"] = np.nan
            panel["iv_call_15"] = np.nan
            panel["atm_iv"] = np.nan

        for key in CONTRACT_COLS:
            col = f"{pre}_{key}_close"
            if col in panel.columns:
                panel[f"basis_{key}"] = (panel[col] - panel["index_close"]) / panel["index_close"]

        panel = add_expiry_and_dividend(panel, prof, pre)

        # ---- 通用别名：指向该市场的主信号合约（季月1 = 02 当季连续）----
        k = SIGNAL_KEY
        alias = {
            "fut_code": f"{pre}_{k}_code",
            "fut_close": f"{pre}_{k}_close",
            "fut_settle": f"{pre}_{k}_settle",
            "fut_oi": f"{pre}_{k}_oi",
            "fut_volume": f"{pre}_{k}_volume",
            "fut_days": f"{pre}_{k}_days",
            "fut_div": f"{pre}_{k}_div",
            "basis_plain": f"basis_{k}",
            "basis": f"basis_{k}",
            "basis_ann": f"basis_{k}_ann",
            "basis_adj": f"basis_{k}_adj",
            "basis_adj_ann": f"basis_{k}_adj_ann",
        }
        for a, src in alias.items():
            panel[a] = panel[src] if src in panel.columns else np.nan

        # ---- 保持对旧列名的兼容（a1000 的既有配置引用 basis_im02*）----
        if market.futures == "IM":
            panel["basis_im02"] = panel["basis"]
            panel["basis_im02_ann"] = panel["basis_ann"]
            panel["basis_im02_adj"] = panel["basis_adj"]
            panel["basis_im02_adj_ann"] = panel["basis_adj_ann"]
    else:
        # ---- 无股指期货 / 期权市场（科创50 / 创业板指 / 中证2000）----
        # 中金所只挂 IM/IC/IF/IH 期货与 MO/IO/HO 期权，这三个指数没有对应品种，
        # 因此：无基差（无期货价）、无隐波曲面与 PCR（无期权）、也无需分红还原
        # （分红还原的唯一用途是修正期货基差）。面板只剩 价格 + 成交量 + ETF 代理。
        if verbose:
            print(f"[2/5] {market.name}：无对应股指期货 / 期权 —— "
                  f"跳过连续合约、隐波曲面与基差派生")
        panel = idx.copy()
        for c in ("iv_ratio", "iv_put_15", "iv_call_15", "atm_iv"):
            panel[c] = np.nan
        panel["fut_code"] = ""
        for c in ("fut_close", "fut_settle", "fut_oi", "fut_volume", "fut_days", "fut_div",
                  "basis_plain", "basis", "basis_ann", "basis_adj", "basis_adj_ann"):
            panel[c] = np.nan

    # ---- ETF 成交活跃度（指数「换手率」的可得代理）----
    if market.etf:
        try:
            e = build_etf(market.etf, force=force_data)
            e = e.drop(columns=[c for c in ("source",) if c in e.columns])
            # 标的本身就是该 ETF 时 etf_close 与 index_close 重复，去掉以免 merge 出 _x/_y
            if market.index_symbol == market.etf:
                e = e.drop(columns=[c for c in ("etf_close",) if c in e.columns])
            panel = panel.merge(e, on="date", how="left")
        except Exception as ex:  # noqa: BLE001
            print(f"  [warn] ETF {market.etf} 数据获取失败：{type(ex).__name__}: {ex}")
            for c in ("etf_turnover", "etf_volume", "etf_amount", "etf_close",
                      "etf_activity", "etf_turnover_ratio"):
                panel[c] = np.nan

    # ---- 可选的第二只 ETF（同一指数的另一只 ETF）→ etf2_* 列 ----
    # 用途：折溢价（etf2_close / index_close）与换手代理的交叉验证。
    # ⚠️ 列名统一加 `etf2_` 前缀，避免与主 ETF 的 merge 冲突。
    if market.etf_extra:
        try:
            e2 = build_etf(market.etf_extra, force=force_data)
            e2 = e2.drop(columns=[c for c in ("source",) if c in e2.columns])
            # 「etf_x」→「etf2_x」（去掉原前缀再加新前缀，避免出现 etf2_etf_x）
            e2 = e2.rename(columns={c: "etf2_" + c[len("etf_"):] for c in e2.columns
                                    if c.startswith("etf_")})
            if market.index_symbol == market.etf_extra:
                e2 = e2.drop(columns=[c for c in ("etf2_close",) if c in e2.columns])
            panel = panel.merge(e2, on="date", how="left")
        except Exception as ex:  # noqa: BLE001
            print(f"  [warn] 第二 ETF {market.etf_extra} 获取失败：{type(ex).__name__}: {ex}")
            for c in ("etf2_turnover", "etf2_volume", "etf2_amount", "etf2_close",
                      "etf2_activity", "etf2_turnover_ratio"):
                panel[c] = np.nan

    # ---- 两融（融券/融资余额，上交所全市场口径的代理）→ margin_* 列 ----
    # 用途：`short_ratio = margin_short / margin_long`（空头拥挤度）等。
    # ⚠️ 只有**上交所**口径、且自 2018-07-10 起有值（属代理变量）。
    # ⚠️ 若面板已有 margin_short（例如探针层已补）则跳过，避免 merge 出 _x/_y。
    if "margin_short" not in panel.columns:
        try:
            # ★★ 必须透传 force（2026-10-20 修）★★
            # `build_margin` 在 `not force` 时**直接 return 旧缓存**，
            # 而这里原先写死 `build_margin("sse")` → force 恒为 False
            # → **两融缓存从来没被刷新过**（实测 2026-10-20 仍停在 10-15，
            #   而源其实已有 10-19）。后果：`short_ratio` 在面板末日为 NaN，
            #   `panic-rsi-sse50` 的「空头拥挤」腿静默退化成只有「深跌」腿。
            mg = build_margin("sse", force=force_data)
            panel["date"] = panel["date"].astype(str)
            panel = panel.merge(mg, on="date", how="left")
        except Exception as ex:  # noqa: BLE001
            print(f"  [warn] 两融数据获取失败：{type(ex).__name__}: {ex}")
            for c in ("margin_short", "margin_long", "margin_short_vol"):
                panel[c] = np.nan

    panel = panel.sort_values("date").reset_index(drop=True)
    panel.insert(0, "market", market.key)
    if write:
        out = DATA_DIR / (_long_panel_name(market)
                          if long_history else market.panel_file)
        panel.to_csv(out, index=False)
        if verbose:
            print(f"\n面板已落盘: {out}  行数={len(panel)}  "
                  f"区间 {panel['date'].iloc[0]} ~ {panel['date'].iloc[-1]}")
            if market.has_futures:
                ivok = panel["iv_ratio"].notna().sum()
                bok = panel["basis_adj_ann"].notna().sum()
                print(f"  IV比值有效: {ivok}/{len(panel)}   年化分红调整基差有效: {bok}/{len(panel)}")
            else:
                print("  无期货 / 期权：IV比值与基差列全为空（预期）")
            if "etf_activity" in panel.columns:
                print(f"  ETF成交活跃度有效: {panel['etf_activity'].notna().sum()}/{len(panel)}")
    return panel


if __name__ == "__main__":
    keys = [a for a in sys.argv[1:] if not a.startswith("-")] or ["a1000"]
    rebuild = "--rebuild-iv" in sys.argv
    long_hist = "--long" in sys.argv
    for k in keys:
        if k not in MARKETS:
            print(f"未知市场：{k}（可选：{list(MARKETS)}）")
            continue
        print(f"\n{'='*70}\n构建 {MARKETS[k].name}"
              f"{'（长历史：指数全历史）' if long_hist else ''}\n{'='*70}")
        build_market_panel(MARKETS[k], rebuild_iv=rebuild, long_history=long_hist)

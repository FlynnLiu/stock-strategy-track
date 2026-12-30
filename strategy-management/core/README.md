# core —— 跨策略通用的回测与追踪框架

`core/` 是这个仓库的**策略框架层**。它的目标是让「新增一个策略」变成**写一份 JSON**，
而不是再写一遍信号状态机和回测代码。

```
get-data/    只负责「取数」   →  产出标准面板（一行一交易日，一列一字段）
core/        只负责「算策略」  →  吃面板、吐信号与净值
<策略目录>/   只负责「做声明」  →  config.json + 入口脚本
```

引擎里**没有任何具体策略的知识**——它不知道「IVR」「基差」是什么，
只知道 `因子 → 条件 → 规则 → 冲突 → 仓位 → 回测` 这条链。

---

## 目录

| 文件 | 职责 |
| --- | --- |
| `spec.py` | 策略规格定义与解析（`FactorSpec` / `RuleSpec` / `ConflictSpec` / `ExecutionSpec` / `MaxHoldSpec` / `BacktestSpec`） |
| `factors.py` | 因子计算注册表（14 种内置类型，可扩展） |
| `signals.py` | 条件评估、规则组合、冲突处置（纯函数层） |
| `engine.py` | 仓位状态机 + 回测 + 绩效指标 → 对外入口 `run(panel, spec)` |
| `report.py` | 配置驱动的自包含 HTML 看板 |
| `pipeline.py` | 运行流水线（落盘 + 追踪日志 + 看板），让策略的 `run.py` 只剩十几行 |
| `research.py` | 参数网格 + 分期/敏感性检验 |

---

## 快速开始：新建一个策略

1. **建目录**，例如 `index-strategy/my-strategy/`

2. **写 `config.json`**（最小可用版）：

```json
{
  "strategy_id": "my-strategy",
  "name": "我的策略",
  "data": { "panel": "../../get-data/data/panel.csv" },

  "factors": [
    { "name": "mom", "kind": "ma_ratio", "source": "index_close",
      "params": { "window": 20 }, "label": "偏离20日均线" }
  ],

  "signals": {
    "rules": [
      { "key": "buy",  "label": "买入", "target_position": 1.0,
        "conditions": [ { "factor": "mom", "op": ">",  "threshold": 0.02 } ] },
      { "key": "sell", "label": "卖出", "target_position": 0.0,
        "conditions": [ { "factor": "mom", "op": "<",  "threshold": -0.02 } ] }
    ],
    "conflict": { "mode": "flat" }
  },

  "execution": { "lag": 1, "price": "open" },
  "backtest":  { "start": "2023-01-01" }
}
```

3. **写 `run.py`**（整个文件就这么长）：

```python
from pathlib import Path
import sys
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from core.pipeline import execute

if __name__ == "__main__":
    execute(HERE / "config.json", HERE)
```

4. **运行**：

```bash
python index-strategy/my-strategy/run.py
# → data/signals.csv, data/metrics.json, index.html, TRACKING.md
```

就这些。**没有写任何策略代码**。

---

## 核心概念

### 1. 因子（Factor）—— 从面板派生的序列

```json
{ "name": "ivr_pct", "kind": "rolling_pct", "source": "ivr_purified", "params": { "window": 90 } }
```

- `name` 是输出列名；`source` 是输入列（**可以是面板列，也可以是另一个因子的 name**）
- 因子可链式引用，形成计算链：

```
iv_ratio →[rolling_residual]→ ivr_purified →[rolling_pct]→ ivr_pct
```

链式依赖由框架自动按拓扑顺序解析，配置里顺序无所谓。

**内置因子类型**（`kind`）：

| kind | 说明 | 关键 params |
| --- | --- | --- |
| `raw` | 直接取列 | `lag` |
| `rolling_pct` | 滚动百分位排名，取值 (0,1] | `window` |
| `rolling_zscore` | 滚动标准化 (x−mean)/std | `window` |
| `rolling_mean` / `rolling_std` | 滚动均值 / 标准差 | `window` |
| `rolling_vol` | 滚动年化波动率 | `window`, `annual` |
| `rolling_residual` | 对另一列滚动 OLS 取**残差**（"纯化"） | `window`, `on` |
| `rolling_beta` | 滚动 OLS 斜率 | `window`, `on` |
| `pct_change` / `diff` | 变化率 / 一阶差分 | `periods` |
| `spread` / `ratio` | 两列之差 / 之比 | `on` |
| `ma_ratio` | 相对均线偏离 x/MA−1 | `window` |
| `ewm` | 指数加权均值 | `span` |
| `atr` | 平均真实波幅（默认 ATR/收盘） | `window`, `high`/`low`/`close`, `relative` |
| `macd` | MACD（默认输出柱值并归一化） | `fast`/`slow`/`signal`, `out`, `norm` |
| `rsi` | 相对强弱指标（0~100） | `window` |
| `drawdown` | 当前回撤（相对历史高点） | `window`（不设则用扩展窗口） |

通用 params：`min_periods`（默认 `max(10, window//3)`，会自动收敛到不超过 window）、
`lag`（先平移，避免用到当日信息）。

> ⚠️ 若因子的 `source` 与 `name` 相同且 `kind` 不是 `raw`，会形成自引用并报错 ——
> 除 `raw`（读同名列）与 `atr`（从 params 取多列）外，都必须显式指定 `source`。

### 2. 规则（Rule）—— 条件触发后调仓

```json
{ "key": "buy", "label": "买入", "logic": "and", "target_position": 1.0, "priority": 10,
  "conditions": [ { "factor": "ivr_pct", "op": ">", "threshold": 0.7 } ] }
```

支持的 `op`：`>` `>=` `<` `<=` `==` `!=` `cross_above` `cross_below`
（`cross_*` 是穿越，即「昨日不满足、今日满足」，适合突破类信号。）

- 条件可比较另一个因子：`{ "factor": "a", "op": ">", "ref_factor": "b" }`
- `logic`：`and`（全部成立）/ `or`（任一成立）
- `target_position`：触发后的目标仓位（1 = 满仓，0 = 空仓，也可给 0.5 半仓）
- 会生成布尔列 `sig_<key>`，也是事件表里的动作名

### 3. 冲突处置（Conflict）—— 多条规则同时触发怎么办

```json
"conflict": { "mode": "flat", "flat_position": 0.0 }
```

| mode | 含义 |
| --- | --- |
| `flat` | **全部平仓**（转空仓观望）——最保守 |
| `priority` | 取 `priority` 最高的规则的目标仓位 |
| `buy` | 取所有触发规则中最大的仓位（偏多） |
| `sell` | 取所有触发规则中最小的仓位（偏空） |
| `hold` | 忽略冲突，维持上一日仓位 |
| `first` | 采用规则列表中靠前的那个 |

### 4. 仓位状态机（隐含语义，很重要）

1. **维持**：当日无任何规则触发 → **维持上一日仓位**，不是每天重置。
2. **预热**：规则引用的因子尚未算出（NaN）→ 保持仓位不动，也不产生事件。
3. **起点归零**：`backtest.start_flat = true` 时，回测起点把仓位与内部状态重置，
   使区间内每一次持仓都能被某个信号解释（事件表自洽）。**建议保持开启**。

### 5. 最大持仓周期（可选）

```json
"max_hold": { "days": 40, "rearm": "signal_reset" }
```

- 仅在「**当日无任何信号触发**」且持仓已达 N 日时才强制平仓
- `rearm`：平仓后何时允许再入场
  - `signal_reset`（默认）需入场信号「先失效再成立」
  - `immediate` 立即允许

⚠️ 这个功能**很容易过拟合**，启用前务必跑 `research.walk_forward`。
见下文「研究方法论」。

### 6. 执行口径（Execution）

```json
"execution": { "lag": 1, "price": "open", "cost_bps": 0 }
```

- `lag`：信号产生后第几个交易日成交（1 = T+1，避免前视）
- `price`：
  - `close` 按 T+lag 收盘价成交，收益 = 收盘-收盘
  - `open` 按 T+lag 开盘价成交，当日收益拆成
    `隔夜段（前收→今开）由旧仓位承担 + 日内段（今开→今收）由新仓位承担`
    —— **这是最贴近实盘的假设**，避免「以收盘价建仓却赚取当日涨幅」的隐性前视
- `cost_bps`：单边成本（手续费+滑点），按换手扣减

### 7. 回测口径（Backtest）

```json
"backtest": { "start": "2023-04-26", "end": null,
              "initial_capital": 1.0, "annual_trading_days": 252,
              "start_flat": true, "benchmark": "buy_hold" }
```

⚠️ **净值序列会在 `backtest.start` 处「重新基准化」**（`engine.run()` 内完成）。

引擎的 `nav` / `nav_bench` 是自**面板首行**起累乘的，而策略在**回测起点之前**（预热段）
同样会按规则持仓 —— 若不重新基准化，`bt` 的净值两条线会各自带一个起始偏移量
（例如创业板指策略 4.29 / 基准 2.36），看板上的「谁跑赢谁」会被扭曲，
`state.nav` 也会与 `metrics.累计收益` 对不上。

因此：**`bt["nav"]` 与 `bt["nav_bench"]` 一律以回测区间重算**
（与 `metrics()` 口径完全一致，`state.nav ≡ 1 + 累计收益`）。
`res.full`（含预热期）保持全历史口径不变 —— 体检 `validation.py` 用的是它的因子列。

---

## 输出物（统一约定）

跑一次 `run.py` 后，策略目录下会得到：

| 文件 | 内容 |
| --- | --- |
| `data/signals.csv` | 回测区间逐日明细（含全部因子、信号、仓位、净值） |
| `data/nav.csv` | 净值曲线（精简） |
| `data/events.csv` | 仓位变化事件表（含触发原因） |
| `data/metrics.json` | 绩效指标（策略 + 基准 + 回测设定） |
| `data/state.json` | 最新状态快照 |
| `index.html` | 自包含看板（无 CDN 依赖，`file://` 直开） |
| `TRACKING.md` | 追加式信号追踪日志（同结论重复运行自动跳过） |

---

## 看板配置（`report` 段）

看板完全由配置驱动。`cards` 在 Python 端格式化，`charts` 交给通用 JS 渲染。

```json
"report": {
  "subtitle": "标的：…　·　执行：…",
  "notes_file": "notes.html",
  "cards": [
    { "label": "累计收益", "from": "metrics.累计收益", "fmt": "pct2",
      "tone": "sign", "note": "基准 {bench.累计收益:pct2}" }
  ],
  "charts": [
    { "id": "c1", "title": "净值走势", "height": 310, "bands": "position",
      "pctFromStart": true,
      "series": [ { "col": "nav", "label": "策略净值", "color": "#d64541", "dp": 4, "seg": true } ],
      "tooltip_extra": [ { "col": "index_close", "label": "中证1000", "dp": 2 } ] },
    { "id": "c2", "title": "信号分位", "yMin": 0, "yMax": 1,
      "hlines": [ { "v": 0.7, "color": "#d64541", "label": "买入阈值 0.7" } ],
      "series": [ { "col": "ivr_pct", "label": "IVR分位", "color": "#d64541" } ] }
  ]
}
```

- `from`：`state.<字段>` / `metrics.<指标>` / `bench.<基准指标>`
- `fmt`：`pct1` `pct2` `num2` `num3` `num4` `int` `raw`
- `tone`：`sign`（正红负绿，符合 A 股习惯）/ `pos` / `neg`
- 卡片 `note` 支持占位符，如 `{metrics.年化波动:pct2}`
- 长文案建议放独立文件（`notes_file`），避免在 JSON 里大量转义引号

### 图表配置项（`charts[]`）

| 键 | 作用 |
| --- | --- |
| `id` / `title` / `desc` | 容器 id、标题、说明文字（`desc` 只渲染，不下发 JS） |
| `height` | 绘图高度（px） |
| `yMin` / `yMax` / `yFmt` | 纵轴范围与格式（`"pct"` 或默认两位小数）。**给了范围 = 固定不缩放** |
| `series[]` | 每条曲线：`col` `label` `color` `w`（线宽）`op`（透明度）`dp`（小数位）`seg`（波段收益） |
| `bands` | 底色带的数据列，如 `"position"` → 标注持仓区间 |
| `hlines[]` | 水平阈值线：`v` `color` `label` |
| `tooltip_extra[]` | tooltip 末尾附加行：`col` `label` `dp` |
| **`pctFromStart`** | **`true` 时 tooltip 里每条曲线额外显示「累计收益」** |
| `pctBase` | 上述百分比的基准值；**未写时自动注入 `backtest.initial_capital`** |
| `pctDp` | 上述百分比的小数位，默认 `2` |
| **`seg`**（series 级） | **`true` 时该曲线额外显示「波段收益」（自最近一次买入起算）** |
| `segCol` | 波段起点的判定列，默认取 `bands`（通常是 `"position"`） |
| **`zoom`** | **底部日期轴 + 缩放，默认 `true`；`false` 关闭** |
| `minSpan` | 缩放时最小可见天数，默认 `12` |

**`pctFromStart` 的语义（累计收益）**：悬停时每条曲线显示 `数值 (±xx.xx%)`，
百分号里的数 = `数值 / pctBase − 1`（**正红负绿**，符合 A 股习惯）。

⚠️ **基准必须用 `initial_capital` 而不是曲线首个有效值**：
`engine.run()` 里 `bt["nav"] = cap × (1+strategy_ret).cumprod()`，
故 **bt 首行 = `cap × (1+r₀)`**（含首日收益）。若用首行做基准，最右端会比
「累计收益」卡差一个首日收益率。用 `cap` 则 `nav_last / cap − 1 ≡ 累计收益`，**完全对齐**。
（`pctBase` 已由 Python 端自动注入，正常无需手写；只有要在非净值图上使用时才需显式给。）

**series 级 `seg` 的语义（波段收益）**：额外的 `⟡ 波段 ±xx.xx% 自 YYYY-MM-DD 起`
= 该点相对**最近一次由空仓转为持仓时的前一日净值**的涨跌幅。

```text
2026-10-13
■ 策略净值: 1.9978 (+99.78%) ⟡ 波段 -7.03% 自 2026-09-16 起
■ 基准（买入持有）: 1.0636 (+6.36%)
▮ 中证1000: 7023.22
```

- 起点判定：`segCol`（默认 `bands` → `position`）某日 `>0` 且前一日 `≤0` → 该日即波段首日。
- **基准 = `nav[波段首日 − 1]`，tooltip 显示的日期就是基准那天**，因此与该日净值**逐位自洽**
  （悬停到那天即可复核）；基准日为第 0 天时改用 `pctBase` 并显示「自 回测起点」。
- 因执行 `lag=1`，`position` 比事件表晚一天启动 → **基准日恰好等于事件表里的买入（BUY）
  日期、净值也与该行一致**，两处可直接对照。
- **空仓日不显示**波段收益；`seg` 与 `pctFromStart` 相互独立。
- 一般只给**策略净值**曲线开：基准（买入持有）全程持仓，波段 ≡ 累计，无意义。

**`zoom` 的语义（底部日期轴）**：每张图下方多一条**缩略日期轴**（全区间曲线 +
持仓底色 + 可拖拽选窗），交互如下。

| 操作 | 效果 |
| --- | --- |
| 底部日期轴滚轮 | 以光标为中心缩放 |
| 主图区滚轮 | 同上（**需先点击图表激活**，避免误拦页面滚动） |
| 底部轴拖拽选窗 / 拖两端手柄 | 平移 / 调整窗口 |
| 主图区拖拽 | 平移窗口 |
| 双击图内任意处 / 「重置缩放」按钮 | 回到全区间 |

- 缩放后 **y 轴按可见区间自动重算**；但 `yMin`/`yMax` **显式给定时不重算**
  （如「分位」图固定 `0~1`）。
- x 轴日期刻度随窗口自适应：窗口 < 110 日时显示为 `MM-DD`，否则 `YY-MM-DD`。
- 日期轴右侧常显当前窗口（`起 ~ 止 · k/n 个交易日`），便于确认缩放范围。

> **当前状态**：六个正式策略的 `c1 净值走势` 图均已开启
> `"pctFromStart": true` 与净值曲线的 `"seg": true`；**全部图表默认带底部日期轴**。
> 探针看板走的是另一套渲染器（`probe/dashboard.py`），未启用以上特性。

未提供 `report` 段时会自动生成「净值图 + 事件表」的默认看板
（默认净值图**已内置** `"pctFromStart": true` 与 `"seg": true`，新策略无需额外配置）。

**「信号事件明细」表固定按时间倒序展示**（最新在前）：
事件常有几十上百条，正序时最关心的「最近发生了什么」要滚到表格底部。
上方的「最近一次」提示取倒序后的第一条，与表格首行一致。
（筛选按钮的次序仍按各动作**首次出现**的先后生成，不随最新事件漂移。）

---

## 研究方法论（强烈建议遵守）

### 网格搜索

```python
from core import run
from core.research import param_grid, summarize

GRID = {
    "factor:ivr_pct:params:window": [40, 60, 90, 120],
    "execution.price": ["close", "open"],
    "max_hold.days": [None, 30, 40],
}
df = param_grid(panel, spec, GRID)
print(summarize(df, "factor:ivr_pct:params:window"))
```

参数路径约定：

| 路径形式 | 作用 |
| --- | --- |
| `factor:<因子名>:window` | 写 `params["window"]`（简写） |
| `factor:<因子名>:params:<键>` | 写 `params[键]` |
| `factor:<因子名>:kind` / `:source` | 改因子类型 / 输入 |
| `rule:<规则名>:threshold` | 改该规则第一个条件的阈值 |
| `backtest.start` / `execution.price` / `max_hold.days` / `conflict.mode` | 嵌套字段（点号逐层下钻） |

### 稳健性检验（**必做**）

```python
from core.research import walk_forward, yearly_returns, sensitivity

walk_forward(panel, spec, [("2023-04-26","2024-12-31"), ("2025-01-01","2026-10-09")],
             candidates={"当前": spec, "候选A": spec_a})
sensitivity(panel, spec, "max_hold.days", [None, 20, 30, 40, 60])
yearly_returns(panel, spec)
```

**为什么必须做**：网格的最优解几乎总能在样本内更漂亮。本框架的真实教训：

- 某策略 **120 日窗口**是网格最优之一（全期年化 25.72%），
  但第一子区间年化 **−1.65%** → 判定为过拟合，否决。
- 某策略 **40 天最大持仓**可把年化从 23.91% 提到 26.64%，
  但全部增益来自 **唯一一次平仓**（2026-03-16），且持仓段最长仅 60 天；
  30 天版 3 次平仓中 2 对 1 错 → 样本 n=1，判定为单点拟合，默认关闭。

**判据**：一个参数若「全期最优」但「分期表现分化」或「敏感性曲线尖刺」，
就应视为噪声；只有分期与敏感性都平缓的参数才值得采用。

---

## 扩展点

### 新增因子类型

在 `factors.py` 里加一个注册函数即可，无需改其他任何文件：

```python
@register("my_factor")
def _my_factor(df, spec) -> pd.Series:
    w = spec.window()
    s = _fetch(df, spec.source)
    return s.rolling(w, min_periods=_min_periods(w, spec.params)).skew()
```

要求：**只用截至当日的信息**（右端对齐），否则会产生前视偏差。

### 新增冲突处置模式

在 `signals.resolve` 里加一个 `mode` 分支，并在 `spec.validate` 的白名单里登记。

---

## 常见陷阱

1. **前视偏差**：任何因子都不能用 `shift(-n)` 或全样本统计量（如全样本均值/分位）。
   框架的 rolling 全部右端对齐当日，但自己写的因子要守住这条。
2. **预热期**：因子 NaN 期间不产生事件，但仓位会保持。若预热期太长，
   会吞掉回测区间开头的一段行情——用 `start` 留足预热。
3. **`start_flat` 一定要开**：否则回测首日会从预热期继承一个无法解释的仓位，
   事件表里会出现「没有买入信号却已持仓」的怪象。
4. **换手率**：本框架每次 `target_position` 变化都计一次换手。
   高频切换的规则（如阈值附近的反复穿越）会显著推高换手，
   记得用 `execution.cost_bps` 评估成本敏感性。
5. **成本为 0 不等于没有成本**：回测默认 `cost_bps=0`，上实盘前应当补测
   （80 次换手 × 单边 3bp ≈ 5% 的累计拖累，不可忽略）。
6. **⚠️ 别把因子命名为引擎内部列名**：引擎会派生若干内部列
   （`pos_turnover` 仓位变化、`cost` 成本、`position` 实际仓位、
   `nav` / `nav_bench` 净值、`strategy_ret` / `benchmark_ret` 收益、
   `target_position` 目标仓位、`action` / `reason` 事件信息）。
   若因子与之**同名**，因子列会被覆盖 → 回测结果可能不变
   （规则评估早于回测），但 **state 快照 / `TRACKING.md` / 看板会显示错值**。
   内部派生列一律以 `pos_` 前缀或语义化后缀区分，因子命名时请避开上表。
   （历史上 `turnover` 就撞过一次，已改名为 `pos_turnover`。）

---

## 过拟合与回测美化检验（`core/validation.py`）

回测好看有很多种「假」的可能，`validation.py` 把它们变成可执行的检验：

| 怀疑 | 检验函数 | 判据 |
| --- | --- | --- |
| 用了未来信息（泄漏） | `leakage_check` | **必须完全相等**，任何差异 → 回测作废 |
| 参数被"调"到最优 | `param_surface` + `surface_matrix` | 最优应在平台而非尖峰；邻域塌陷 = 过拟合 |
| 只知道这一段历史 | `rolling_oos` | 测试段应保留大部分收益 |
| 恰好赶上了行情 | `random_shift_test` | p < 0.05（保持仓位结构，随机旋转时点） |
| 没跑赢随机择时 | `random_signal_test` | p < 0.05（随机进出，同持仓分布） |
| 收益集中在少数几天 | `concentration_benchmark` | 与**买入持有**对比，更分散才行 |
| 靠试参数试出来的 | `deflated_sharpe` + `dsr_breakeven` | DSR > 0.95；关注**临界试错次数** |
| 没算成本 | `cost_sensitivity` | 加 5bp 后仍成立 |
| 依赖"恰好能成交" | `lag_sensitivity` | 延迟 2 天仍成立；骤降 = 边缘极短 |
| 换个市场就失效 | `transfer_test` | 同一配置换标的仍有效（**最强检验**） |
| 结果是否靠运气 | `bootstrap_ci` | P(年化≤0) 应很小 |

### 为什么 `transfer_test` 最强

其它检验都在**同一段历史**上做，无法排除"这段历史恰好特殊"。
换到另一个指数 = 换了一段完全不同的行情、成分股、参与者结构。
若逻辑是真的，应当仍有效；若只是拟合，多半失效。

### 一个真实案例（panic-basis-a1000）

该项目 11 项检验 8 项通过，但 `transfer_test` **未通过**：

| 市场 | 超额年化 |
| --- | --- |
| 中证1000（原市场） | **+21.5%** |
| 沪深300 | −2.7% |
| 上证50 | +1.4% |

进一步用 `diagnose.py` 归因发现：**不是纯噪声，而是结构性差异** ——
`basis_pct` 的 IC 随市值单调递降
（中证1000 +0.168 → 中证500 +0.061 → 沪深300 −0.059 → 上证50 −0.114），
符号无杂乱反转。结论：策略应定位为「中证1000 专属」，不可外推。

**教训**：`transfer_test` 失败不等于"策略无效"，也可能是"市场特异"。
要区分两者，必须做**跨规模/跨品种的横截面归因**（本项目的 `cap_gradient`），
看规律是单调的还是杂乱的。

### 已固化的方法论

`get-data/markets.py` 把面板构建泛化到任意 (期货, 期权, 指数, 全收益指数) 组合，
内置 a1000 / hs300 / sse50 / csi500 四个市场，`transfer_test` 可直接取用。
新增市场只需在 `MARKETS` 里加一行。

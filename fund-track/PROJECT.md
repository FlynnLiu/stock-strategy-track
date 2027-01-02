# fund-track · 资金追踪项目约定（当前生效版）

> 生效日期：2026-12-27；2026-12-29 更新为子 Tab 直接集成；**2027-01-01 新增「首页」与「模拟仓」两个子 Tab（共 5 个子 Tab）**。
> 详细业务公式见各子目录 `README.md`（首页见 `home/README.md`）；根仓库通用铁律见 `../docs/CONVENTIONS.md`。

## 1. 当前范围与页面结构

- 一级归属：本仓库（stock-strategy-track）根 `index.html` 第 3 个一级 Tab「资金追踪」（共 4 个：波段追踪 → 策略追踪 → **资金追踪** → 题材追踪） → `fund-track/index.html`（单页集成汇总页：5 个子 Tab 直接集成在独立 Shadow DOM 中，无 iframe）。
- 汇总页固定 **5 个页内子 Tab**（展示顺序由 `build_page.MODULE_META` 决定）：
  1. `home` · **首页**（默认激活，第一屏为 `rhythm_model.py` + `rhythm_section.py` 的短线顶底节奏研判台；下方为原六支柱中线仓位辅助参考、品种名单、行为与底部附录）
  2. `sim-portfolio` · **模拟仓**（第一节为 `rhythm_sim.py` 节奏信号复盘，读取 `records.json["rhythm_journal"]`；后段为原中线仓位模拟仓，读取 `journal`。两套信号各自独立落盘、历史永不回改）
  3. `index-futures` · **股指期货**
  4. `etf-flow` · **被动 / 国家队**
  5. `basis` · **对冲 / 量化**
- 未恢复的 5 个旧子模块（`northbound`、`holders`、`margin`、`turnover`、`unlock`）不在仓库、不在 Tab、不在注册表中。

## 2. 单一真相源、双顺序与防漂移机制

- **展示顺序**：`build_page.py` 的 `MODULE_META`（`home` 第 1，默认 `i === 0` 激活）。
- **执行顺序**：`update.py` 的 `MODULES` 键序（`index-futures → etf-flow → basis → home → sim-portfolio`；`home` 读取最新 `basis`/`etf-flow` 数据，并在步骤末尾调用 `sim-portfolio/gen_html.py` 联动同步台账；`sim-portfolio` 自身幂等）。
- `update.py summary_order()` 以 `build_page.MODULE_META` 的 `id` 列表为期望值，与生成页面 `var MODULES` 中的顺序比对；`sync_summary()` 同步副标题「数据截至 YYYY-MM-DD」，最后调用 `build_page.build()` 全量重装集成页。
- `--check` 同时校验 5 个模块的数据/页面状态与 `build_page.py --check`（无 iframe、不滞后于子页面）。

### 首页（`home`）生成与集成特别约定（改动时必守）

- **纯标准库链路**：`deriv_features.py` → `deriv_model.py`（中线仓位）与 `rhythm_model.py`（短线节奏）→ `gen_html.py` 全部只用标准库；离线研究脚本（`research.py`、`validate_final.py`、`experiment_regime.py`）才依赖 numpy/scipy。
- **研究与页面同源**：回测与页面展示调用同一个 `deriv_model.compute_all()` 与 `backtest_all()`（纯 Python 现金+份额记账模拟），禁止页面另写一套打分。
- **防过拟合红线**：中线方向权重/阈值冻结在 `deriv_model.py`；短线节奏参数冻结在 `rhythm_model.py:FROZEN_RULES`（尤其 `TOP_WARN` 自首轮盲测后从未改过）。`7/21 之后` 的数据不得用于回头调参。页面上必须严格区分「零窥视盲测」（仅 `TOP_WARN`）与「参考对照」（`BOT_CONFIRM` 等规则归纳时参考过 OOS 整体表现，需标注非首次盲测，未来真实检验靠模拟仓 `realtime` 落盘）。
- **Shadow DOM 抽取约束**（`build_page.extract_module`）：
  - **严禁把原 `body` 的 padding 直接放 `:host`**：外层汇总页有 `* { margin:0; padding:0 }`，按 CSS 规范外部规则优先级高于 shadow 内 `:host`，会把 `:host` padding 抹成 0 导致标题紧贴 Tab 栏。`extract_module` 已将 `:root`→`:host`（仅变量），原 `body`→**内层 `.mod-body` 包裹 div**（padding/字体/背景写在这里），改动 `extract_module` 时不得回退；
  - 自定义 CSS 必须放进第一个 `<style>` 块内（`gen_html.py` 用 `html_str.replace("</style>", EXTRA_CSS + "</style>", 1)` 注入）；
  - 不要在 `<body>` 里放 `<script type="application/json">`（会被剥离）——数据直接以 `var FH_D = {...}` 写在正文内联 `<script>` 中，且 JSON 转义 `</script`；
  - JS 内不用内联 `onclick="函数名()"`（IIFE 包裹后函数不在全局），统一用 `addEventListener` 绑定；
  - Chart.js 只在 `<body>` 由 `PK.page(..., chart_js=True)` 引一次 CDN（集成器跳过带 `src` 的脚本，外层只加载一次），且 JS 里写 `typeof Chart !== 'undefined'` 兜底；
  - **先写 `analysis.json`，再写 `index.html`**，保证 `index.html` 修改时间不早于数据文件（`module_status` 的 `stale` 判定依赖这一点）；
  - `home/analysis.json` 保留顶层 `"daily": [..., {"date": "YYYY-MM-DD"}]`，供 `build_page.latest_date()` 与 `update.py latest` 路径 `("daily", -1, "date")` 自动读取最新日期。

## 3. 口令边界（防串台铁律）

- **「更新资金追踪」** = 更新全部 5 个子 Tab（数据模块先跑、首页与模拟仓后跑）：`cd fund-track && python update.py 更新资金追踪`。
- **「更新资金首页」** = 更新 `home` 子模块（刷新面板并重算首页信号与页面），并联动更新模拟仓台账。
- **「更新模拟仓」/「模拟仓」/「更新资金模拟仓」** = 单独追加最新交易日预判到模拟仓台账并更新页面（模拟仓规则详见 `sim-portfolio/README.md`）。
- **「更新今日数据」「更新数据」归操作追踪（`money-management`）**，在 `fund-track/update.py` 中被显式拒绝。

## 4. 仓库独立性

- 所有路径相对 `fund-track/` 自身解析，不读取外部 `stock` 目录，不占用 8775 / 8777 或其他端口。

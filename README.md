# stock-strategy-track · 波段追踪 + 策略追踪 + 资金追踪 + 题材追踪（四模块打包）

本仓库是 `stock-track` 工作台的**四模块精简版**，只保留四个一级 Tab：

| # | Tab | 页面 | 目录 / 运行方式 | 说明 |
|---|---|---|---|---|
| 1 | **波段追踪** | `point-track/index.html` | `point-track/` · 本地服务端口 **8775** | 39 只个股（每只 100 万，合计 3900 万）× 四策略（策略1 5日线 / 策略2 5日线防贴顶+ATR止损 / 策略3 60min / 策略4 资金流CMF）；四本模拟仓并行；116 只四策略回测；支持个股/ETF 指标详情页 |
| 2 | **策略追踪** | `strategy-management/index.html` | `strategy-management/` · **无常驻服务** | 6 个指数择时策略（上证50 / 沪深300 / 中证500 / 中证1000 / 创业板指 / 科创50）与模拟盘（基准 2026-09-30，回测自 2023-04-26）；含底池页与按月收益汇总 |
| 3 | **资金追踪** | `fund-track/index.html` | `fund-track/` · **无常驻服务**（纯静态页 + 手动更新） | 5 个子 Tab 直接集成（无 iframe）：**首页**（短线顶底节奏 + 中线仓位参考）/ **模拟仓**（逐日预判台账与命中复盘）/ 股指期货 / 被动·国家队 / 对冲·量化 · 天级别盘后数据（部分 T+1） |
| 4 | **题材追踪** | `theme-track/index.html` | `theme-track/` · **无 HTTP 端口**；本地定时调度进程 `rt_service.py`（可选） | 提前埋伏 1~2 周趋势题材：A 外部催化 / B 预期差 / C 盘面资金 三轴评分 + 生命周期；**实时追踪首页**（当日操作结论 + 每题材弹性核心/趋势中军/扩散后排各 2 只）+ **模拟仓**（资金上限 1 亿）+ 交易日 09:25 起每 30 分钟一档的定时信号 |

> 根 `index.html` 只用 iframe 聚合上面四个 Tab；**不包含**盘中追踪、日内追踪、操作追踪、资产追踪。
> `stock-detail/` 不是一级 Tab，是波段追踪标的名称格点击进入的指标详情页（服务 8775 同时提供 `GET /detail`）。
> 四个模块**彼此完全解耦**：各自目录内自带代码、数据快照与交易日历，不互相 `import`、不读写对方的文件，也不依赖原 `stock-track` 仓库（未包含 `scripts/shortcut.py` 等原仓库入口，命令直接在各模块目录下执行）。

## 目录结构

```text
stock-strategy-track/
├─ index.html                       # 根工作台（只含波段追踪 / 策略追踪 / 资金追踪 / 题材追踪四个 Tab）
├─ requirements.txt                 # requests / numpy / pandas / scipy / akshare
├─ README.md
├─ AGENT_PROMPT_WINDOWS.md          # 给 Windows 新 Agent 的安装启动提示词
├─ point-track/                     # 波段追踪（端口 8775）
│  ├─ service.py                    # 启动 / 停止 / 状态 / 单轮刷新
│  ├─ build.py                      # 重建 point-track/index.html
│  ├─ core/                         # 策略、指标、账本、交易日历、跨平台进程
│  ├─ data/                         # 39 只个股行情、四本模拟仓、回测结果（快照）
│  └─ ...
├─ strategy-management/             # 策略追踪（静态页，无长驻服务）
│  ├─ update_all.py                 # 更新数据/信号并重建页面
│  ├─ build_dashboard.py / build_overview.py / build_pool.py
│  ├─ core/                         # 回测引擎、因子、信号、报告
│  ├─ index-strategy/               # 6 个指数策略配置、数据、看板
│  ├─ paper/                        # 模拟盘账本 + paper.html + pool.html（底池）
│  └─ get-data/                     # 行情面板构建脚本与缓存
├─ fund-track/                      # 资金追踪（静态页，无长驻服务；5 个子 Tab 直接集成无 iframe）
│  ├─ update.py                     # 总入口：更新资金追踪 / 更新资金首页 / 更新模拟仓 / --check
│  ├─ build_page.py                 # 重建 fund-track/index.html（5 个子 Tab 集成页）
│  ├─ home/                         # 首页：deriv_model.py（六支柱，辅助）、rhythm_model.py（短线节奏）、gen_html.py
│  ├─ sim-portfolio/                # 模拟仓：gen_html.py、rhythm_sim.py、records.json、summary.json
│  ├─ index-futures/ etf-flow/ basis/   # 股指期货 / 被动·国家队 / 对冲·量化 三个数据子 Tab
│  └─ get-data/                     # 取数与公共 page_kit
├─ theme-track/                     # 题材追踪（静态页 + 无 HTTP 端口的本地定时调度）
│  ├─ update.py                     # 更新题材追踪（在线）/ --offline（离线重建）/ --check（自检）
│  ├─ build.py                      # 用 data/latest_bundle.json 重建 index.html
│  ├─ rt_service.py                 # 定时信号调度（start/stop/status/preview/close-fill/run-now）
│  ├─ scoring.py live_strategy.py cases_replay.py selfcheck.py
│  ├─ themes.json catalysts.json calendar.json cases.json
│  ├─ data/                         # 行情缓存、latest_bundle、模拟仓账本、自检报告；holidays.json（交易日历，模块自带）
│  └─ get-data/                     # 行情 / 新闻抓取
├─ stock-detail/                    # 指标详情页（非 Tab，供波段追踪点击名称进入）
├─ scripts/pyfind.sh                # macOS/Linux 的 .sh 启动包装使用（Windows 可忽略）
└─ docs/                            # 四模块专用文档（见 docs/README.md）
```

## 快速开始（Windows / PowerShell）

要求：**Python ≥ 3.10**、Git；能访问行情源（`qt.gtimg.cn` / `finance.sina.com.cn` / 中金所等）。

```powershell
# 1) 克隆到本地（把 <GIT_URL> 换成实际仓库地址）
git clone <GIT_URL> stock-strategy-track
cd stock-strategy-track

# 2) 建虚拟环境并安装依赖
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 3) 先用已有快照校验策略追踪（重算信号并重建页面；不重建历史面板）
cd strategy-management
..\.venv\Scripts\python.exe update_all.py signal
cd ..

# 4) 校验资金追踪（纯本地巡检，不联网）
cd fund-track
..\.venv\Scripts\python.exe update.py --check
cd ..

# 5) 校验题材追踪（纯本地自检 + 零网络离线重建页面）
cd theme-track
..\.venv\Scripts\python.exe update.py --check
..\.venv\Scripts\python.exe update.py 更新题材追踪 --offline
cd ..

# 6) 联网更新策略追踪（拉最新面板 + 重算信号 + 重建页面；耗时数分钟）
cd strategy-management
..\.venv\Scripts\python.exe update_all.py all
cd ..

# 7) 启动波段追踪（后台常驻，端口 8775）
cd point-track
..\.venv\Scripts\python.exe service.py start
..\.venv\Scripts\python.exe service.py status
cd ..

# 8) 打开根工作台（或浏览器打开 http://127.0.0.1:8775/ 直接看波段页）
Start-Process .\index.html
```

Windows 下**不需要运行 `.sh` 脚本**（`start_track.sh` / `track.sh` 只用于 macOS/Linux）。  
`daily-track`、`8777`、`realtime.html` 已不在本仓库，**不要启动 8777**。

### 日常命令

| 目的 | 命令（在仓库根目录执行） |
|---|---|
| 启动波段追踪 | `cd point-track; ..\.venv\Scripts\python.exe service.py start` |
| 查看波段状态 | `cd point-track; ..\.venv\Scripts\python.exe service.py status` |
| 停止波段追踪 | `cd point-track; ..\.venv\Scripts\python.exe service.py stop` |
| 重启波段追踪 | `cd point-track; ..\.venv\Scripts\python.exe service.py restart` |
| 只看一轮波段刷新结果 | `cd point-track; ..\.venv\Scripts\python.exe service.py once`（联网、可能较慢） |
| 更新策略追踪（数据+信号） | `cd strategy-management; ..\.venv\Scripts\python.exe update_all.py all` |
| 只重算策略信号（不重建历史面板） | `cd strategy-management; ..\.venv\Scripts\python.exe update_all.py signal` |
| 只更新策略数据 | `cd strategy-management; ..\.venv\Scripts\python.exe update_all.py data` |
| **更新资金追踪**（全量 5 个子 Tab，约 6~8 分钟） | `cd fund-track; ..\.venv\Scripts\python.exe update.py 更新资金追踪` |
| 只更新资金首页（联动模拟仓，约 3~10 秒） | `cd fund-track; ..\.venv\Scripts\python.exe update.py 更新资金首页` |
| 只更新资金模拟仓（本地幂等，约 1~2 秒） | `cd fund-track; ..\.venv\Scripts\python.exe update.py 更新模拟仓` |
| 资金追踪巡检（不取数） | `cd fund-track; ..\.venv\Scripts\python.exe update.py --check` |
| **更新题材追踪**（在线：拉行情/新闻 → 打分回放 → 自检 → 建页，数分钟） | `cd theme-track; ..\.venv\Scripts\python.exe update.py 更新题材追踪` |
| 题材追踪离线重建（零网络） | `cd theme-track; ..\.venv\Scripts\python.exe update.py 更新题材追踪 --offline` |
| 题材追踪只自检（不写产物） | `cd theme-track; ..\.venv\Scripts\python.exe update.py --check` |
| 启动题材信号定时调度（无 HTTP 端口） | `cd theme-track; ..\.venv\Scripts\python.exe rt_service.py start` |
| 查看 / 停止题材信号定时调度 | `cd theme-track; ..\.venv\Scripts\python.exe rt_service.py status` ／ `... rt_service.py stop` |

### 页面入口

- 根工作台（四个 Tab）：直接打开仓库根 `index.html`。
- 波段追踪：`point-track/index.html` 或 `http://127.0.0.1:8775/`（服务会持续更新页面与数据）。
- 策略追踪：`strategy-management/index.html`（静态页；更新后刷新浏览器）。
- 底池页（含按月收益汇总）：`strategy-management/paper/pool.html`。
- 个股指标详情：由波段页标的名称格进入 `stock-detail/index.html?code=XXXXXX&src=point`。
- 资金追踪：`fund-track/index.html`（静态页；5 个子 Tab：首页/模拟仓/股指期货/被动·国家队/对冲·量化）。
- 题材追踪：`theme-track/index.html`（静态页；实时追踪首页 + 模拟仓 + 埋伏雷达等 6 个子 Tab）。

## 数据快照与更新

- 本仓库自带截至 **2026-12-30 / 2026-12-31** 的行情、模拟仓、策略与题材快照；克隆后无需重新下载历史数据即可先打开页面。
- 波段追踪：`service.py start` 后在交易时段按 30 分钟节奏自动刷新（收盘后定稿补刷）；也可手动执行 `service.py once`。
- 策略追踪：无常驻服务，需要手动或由 Agent 执行 `update_all.py all`。`all` 需要网络；若当前网络不可用，已复制的静态页面仍可直接打开，`signal` 只基于现有面板重算（模拟盘重估仍可能访问行情）。
- 资金追踪：无常驻服务。`update.py 更新资金追踪` 需网络（取中金所/ETF 申赎/期权等数据），纯本地 `--check` 不联网；`更新模拟仓` 为本地幂等操作。
- 题材追踪：题材池（`themes.json`）/催化库（`catalysts.json`）/日历（`calendar.json`）只由手动 `update.py 更新题材追踪` 修改；`rt_service.py` 只在交易日 09:25 起每 30 分钟一档刷新操作信号并驱动模拟仓，**不自动改题材**；收盘后不刷新。交易日历使用模块自带的 `theme-track/data/holidays.json`（不依赖其他模块）。
- 运行产物（`*.pid`、`*.log`、`*.lock`、`rt_heartbeat.json`、`m30_cache.json`、`live.json`、归档）不纳入版本库，已在 `.gitignore` 中忽略。

## 文档

- [`docs/README.md`](docs/README.md)：四模块文档索引
- [`docs/SETUP.md`](docs/SETUP.md)：Windows / macOS 安装、启动与验收
- [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md)：四模块开发与页面生成约定
- [`AGENT_PROMPT_WINDOWS.md`](AGENT_PROMPT_WINDOWS.md)：可直接交给 Windows Agent 的提示词
- 波段追踪详细口径：`point-track/PROJECT.md`、`point-track/FILES.md`、`point-track/RECOVERY.md`
- 策略追踪详细口径：`strategy-management/README.md`、`strategy-management/core/README.md`、`strategy-management/get-data/README.md`
- 资金追踪详细口径：`fund-track/README.md`、`fund-track/PROJECT.md`、`fund-track/home/README.md`、`fund-track/sim-portfolio/README.md`
- 题材追踪详细口径：`theme-track/README.md`、`theme-track/PROJECT.md`

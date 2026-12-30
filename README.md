# stock-strategy-track · 波段追踪 + 策略追踪（双模块打包）

本仓库是 `stock-track` 工作台的**双模块精简版**，只保留两个一级 Tab：

| # | Tab | 页面 | 目录 / 运行方式 | 说明 |
|---|---|---|---|---|
| 1 | **波段追踪** | `point-track/index.html` | `point-track/` · 本地服务端口 **8775** | 39 只个股（每只 100 万，合计 3900 万）× 四策略（策略1 5日线 / 策略2 5日线防贴顶+ATR止损 / 策略3 60min / 策略4 资金流CMF）；四本模拟仓并行；116 只四策略回测；支持个股/ETF 指标详情页 |
| 2 | **策略追踪** | `strategy-management/index.html` | `strategy-management/` · **无常驻服务** | 6 个指数择时策略（上证50 / 沪深300 / 中证500 / 中证1000 / 创业板指 / 科创50）与模拟盘（基准 2026-09-30，回测自 2023-04-26）；含底池页与按月收益汇总 |

> 根 `index.html` 只用 iframe 聚合上面两个 Tab；**不包含**盘中追踪、日内追踪、资金追踪、操作追踪、资产追踪。
> `stock-detail/` 不是一级 Tab，是波段追踪标的名称格点击进入的指标详情页（服务 8775 同时提供 `GET /detail`）。

## 目录结构

```text
stock-strategy-track/
├─ index.html                       # 根工作台（只含波段追踪 / 策略追踪两个 Tab）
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
├─ stock-detail/                    # 指标详情页（非 Tab，供波段追踪点击名称进入）
├─ scripts/pyfind.sh                # macOS/Linux 的 .sh 启动包装使用（Windows 可忽略）
└─ docs/                            # 双模块专用文档（见 docs/README.md）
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

# 4) 联网更新策略追踪（拉最新面板 + 重算信号 + 重建页面；耗时数分钟）
cd strategy-management
..\.venv\Scripts\python.exe update_all.py all
cd ..

# 5) 启动波段追踪（后台常驻，端口 8775）
cd point-track
..\.venv\Scripts\python.exe service.py start
..\.venv\Scripts\python.exe service.py status
cd ..

# 6) 打开根工作台（或浏览器打开 http://127.0.0.1:8775/ 直接看波段页）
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

### 页面入口

- 根工作台（两个 Tab）：直接打开仓库根 `index.html`。
- 波段追踪：`point-track/index.html` 或 `http://127.0.0.1:8775/`（服务会持续更新页面与数据）。
- 策略追踪：`strategy-management/index.html`（静态页；更新后刷新浏览器）。
- 底池页（含按月收益汇总）：`strategy-management/paper/pool.html`。
- 个股指标详情：由波段页标的名称格进入 `stock-detail/index.html?code=XXXXXX&src=point`。

## 数据快照与更新

- 本仓库自带截至 **2026-12-30** 的行情/模拟仓/策略快照；克隆后无需重新下载历史数据即可先打开页面。
- 波段追踪：`service.py start` 后在交易时段按 30 分钟节奏自动刷新（收盘后定稿补刷）；也可手动执行 `service.py once`。
- 策略追踪：无常驻服务，需要手动或由 Agent 执行 `update_all.py all`。`all` 需要网络；若当前网络不可用，已复制的静态页面仍可直接打开，`signal` 只基于现有面板重算（模拟盘重估仍可能访问行情）。
- 运行产物（`*.pid`、`*.log`、`m30_cache.json`、`live.json`、归档）不纳入版本库，已在 `.gitignore` 中忽略。

## 文档

- [`docs/README.md`](docs/README.md)：双模块文档索引
- [`docs/SETUP.md`](docs/SETUP.md)：Windows / macOS 安装、启动与验收
- [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md)：双模块开发与页面生成约定
- [`AGENT_PROMPT_WINDOWS.md`](AGENT_PROMPT_WINDOWS.md)：可直接交给 Windows Agent 的提示词
- 波段追踪详细口径：`point-track/PROJECT.md`、`point-track/FILES.md`、`point-track/RECOVERY.md`
- 策略追踪详细口径：`strategy-management/README.md`、`strategy-management/core/README.md`、`strategy-management/get-data/README.md`

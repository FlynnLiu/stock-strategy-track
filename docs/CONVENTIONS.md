# stock-strategy-track · 四模块约定（精简版）

本文件覆盖波段追踪（point-track）、策略追踪（strategy-management）、资金追踪（fund-track）与题材追踪（theme-track）四个模块；完整历史约定见原 `stock-track/docs/CONVENTIONS.md`。

## 模块与端口

| 模块 | 目录 | 运行形态 | 端口 | 生成页面 |
|---|---|---|---|---|
| 波段追踪 | `point-track/` | 本地常驻服务 | **8775** | `point-track/index.html`（由 `build.py` / `service.py` 重建） |
| 策略追踪 | `strategy-management/` | 无常驻服务，手动更新 | 无 | `index.html`、`overview.html`、`paper/paper.html`、`paper/pool.html` |
| 资金追踪 | `fund-track/` | 无常驻服务，手动更新 | 无 | `fund-track/index.html`（5 个子 Tab 直接集成，无 iframe）+ `home/index.html`、`sim-portfolio/index.html`、`index-futures/index.html`、`etf-flow/index.html`、`basis/index.html` |
| 题材追踪 | `theme-track/` | 无常驻 HTTP 端口；本地定时调度进程 `rt_service.py`（可选，`start/stop/status`） | 无 | `theme-track/index.html`（6 个子 Tab 单页） |
| 指标详情（非 Tab） | `stock-detail/` | 由 8775 `/detail` 提供数据 | 复用 8775 | `stock-detail/index.html` |

## 页面与数据

- **涨红跌绿**（A 股惯例）；金额/净值按各页面现有格式。
- 根 `index.html` 只做一级 Tab 的 iframe 聚合，改 Tab 只改 `MODULES` 数组；当前有四个模块：波段追踪、策略追踪、资金追踪、题材追踪。
- 生成页不要手改：波段改 `point-track/build.py` 后运行 `python build.py`（需要服务运行/渲染器可用时）或由 `service.py` 刷新时重建；策略改 `strategy-management/build_*.py` / `paper_sync.py`，跑 `python update_all.py signal` 或 `all` 重建。
- 策略追踪的底池页 `paper/pool.html` 由 `build_pool.py::build()` 生成，含累计表、按月收益汇总（`monthly_tables`）与各策略月度矩阵。
- 策略追踪模拟盘账本在 `paper/{sid}/`（`equity.csv` / `summary.json` / `ledger.csv`）；完整重放/回溯需用户明确指令，日常只做 `update_all.py all` 增量更新。
- 波段追踪模拟仓在 `point-track/data/account_*.json`；不要随意运行 `rebuild_accounts.py` 或 `recover.sh`。
- 资金追踪 5 个子 Tab 为 Shadow DOM 直接集成（`fund-track/build_page.py`，`:root`→`:host`、`body`→`.mod-body` 不可改回）；生成页由 `home/gen_html.py`、`sim-portfolio/gen_html.py`、`index-futures|etf-flow|basis/gen_html.py` 与 `build_page.py` 重建，**不要手改**。
- 资金追踪模拟仓台账 `fund-track/sim-portfolio/records.json`：顶层 `journal`（中线仓位）与 `rhythm_journal`（短线节奏）两套账本**已存在日期的记录永不改写**；更新先写 JSON 再写 HTML，最后 `build_page.py` 重建。
- 题材追踪页面由 `theme-track/build.py`（或 `update.py`）生成，**不要手改 `theme-track/index.html`**；`themes.json` / `catalysts.json` / `calendar.json` 只由手动「更新题材追踪」更新；模拟仓账本 `theme-track/data/sim_account.json`、`rt_state.json`、`signal_history.json` 不要手工编辑。
- 题材追踪交易日历为模块内自带的 `theme-track/data/holidays.json`（不读其他模块目录）。

## 运行与依赖

- Python ≥ 3.10；依赖见根 `requirements.txt`（`requests`、`numpy`、`pandas`、`scipy`、`akshare`）。
- Windows 用 `python service.py start|stop|status|restart|once`（题材追踪用 `python rt_service.py start|stop|status`）；`.sh` 包装（`track.sh` / `start_track.sh`）仅 macOS/Linux。
- 跨平台进程探活/终止：波段追踪用 `point-track/core/procs.py`；题材追踪调度器 `theme-track/rt_service.py` 内置 `_proc_alive/_proc_cmdline/_terminate_pid`（Windows 用 OpenProcess/tasklist/PowerShell 命令行校验，POSIX 用 kill(0)/ps），文件锁 Windows 用 `msvcrt.locking`（POSIX 用 `fcntl.flock`）。**Windows 下不要直接用 `os.kill(pid, 0)`**（会杀进程）。
- 时间/交易日判断走各模块的交易日历与收盘定稿逻辑，不要用本机日期硬编码。
- 所有文本读写显式 `encoding="utf-8"`；路径用 `pathlib`。

## 研究文档

- 仅保留与这四个模块相关的文档（见 `docs/README.md`）；原仓库的盘中、日内、操作、资产文档不在此项目内。
- 研究结论写入 `docs/` 时标注日期与「只研究不改生产」边界。

# 给 Windows 新 Agent 的提示词（直接复制）

> 使用前把下面第一段的 `<GIT_URL>` 替换成实际仓库地址，然后整段发给新 Agent。

---

你是一名运行在 **Windows（PowerShell）** 上的项目部署助手。请把下面的 `stock-strategy-track` 项目克隆到本地、安装依赖、启动并验收；这是一个只包含「波段追踪」「策略追踪」「资金追踪」「题材追踪」四个 Tab 的 A 股本地追踪工作台（四个模块彼此独立，可各自单独运行）。

**仓库地址**：`<GIT_URL>`  
**建议安装目录**：`C:\Users\<你的用户名>\Documents\stock-strategy-track`（如果当前工作目录已有项目文件夹，可在其中执行；不要覆盖已存在的无关目录）。

请严格按以下步骤执行，并在最后用中文汇报每一步的结果：

### 1. 检查环境
```powershell
python --version
py -3 --version
git --version
```
- 需要 **Python ≥ 3.10** 和 Git。若 `py` 不可用就用 `python`；若 Python < 3.10 或未安装，先明确报告，不要继续用旧 Python 跑。
- 不要修改系统级 Python 环境，项目的所有安装都放进项目内的 `.venv`。

### 2. 克隆项目
```powershell
cd $HOME\Documents
git clone <GIT_URL> stock-strategy-track
cd stock-strategy-track
```
- 如果目录已存在：先进入目录执行 `git status` / `git pull`，确认不是用户的其他文件；**不要删除或覆盖用户已有文件**。
- 确认根目录有 `index.html`、`README.md`、`requirements.txt`，以及四个模块：
  - `point-track\service.py`
  - `strategy-management\update_all.py`、`strategy-management\paper\pool.html`
  - `fund-track\update.py`、`fund-track\build_page.py`、`fund-track\index.html`
  - `theme-track\update.py`、`theme-track\rt_service.py`、`theme-track\data\holidays.json`、`theme-track\index.html`
  - `stock-detail\index.html`

### 3. 创建虚拟环境并安装依赖
```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```
- 如果 `py -3.11` 不存在，改用当前可用的 `py -3` 或 `python`，但必须保证版本 ≥ 3.10。
- 依赖为 `requests pandas numpy scipy akshare`。安装失败时把完整报错贴出来，不要跳过。
- 之后所有 Python 命令都用 `.\.venv\Scripts\python.exe`。

### 4. 先用已有快照校验策略追踪（不重建历史面板）
```powershell
cd strategy-management
..\.venv\Scripts\python.exe update_all.py signal
cd ..
```
- 该步骤基于仓库自带快照重算 6 个策略信号并重建 `index.html` / `overview.html` / `paper/paper.html` / `paper/pool.html`（不重建历史面板；模拟盘重估可能仍会访问行情接口）。用来验证依赖与代码完整。
- 成功后检查 `strategy-management\paper\` 下应有 6 个策略目录，每个都有 `summary.json`、`equity.csv`、`ledger.csv`；`paper\pool.html` 应包含「按月收益汇总」文字。
- 若仅行情相关告警但页面/6 个策略摘要仍生成，可继续；若直接报错退出，则停止并汇报报错，不要手改生成页面。

### 5. 校验资金追踪（纯本地，不联网）
```powershell
cd fund-track
..\.venv\Scripts\python.exe update.py --check
cd ..
```
- `update.py --check` 只做本地巡检（数据最新日期、页面是否滞后、汇总页 Tab 顺序、无 iframe 集成检查），不取数。
- 再验证一次本地幂等重建（约 2 秒，不联网）：
```powershell
cd fund-track
..\.venv\Scripts\python.exe update.py 更新模拟仓
..\.venv\Scripts\python.exe build_page.py
cd ..
```
- 成功后 `fund-track\index.html` 应包含 5 个子 Tab；`fund-track\sim-portfolio\records.json` 顶层应有 `journal` 与 `rhythm_journal` 两套台账。
- **不要**运行 `update.py 更新资金追踪` 做全量联网更新（耗时 6~8 分钟，且非必需）；不要手改 `records.json` 的既有历史记录。

### 6. 校验题材追踪（离线自检 + 零网络重建页面）
```powershell
cd theme-track
..\.venv\Scripts\python.exe update.py --check
..\.venv\Scripts\python.exe update.py 更新题材追踪 --offline
..\.venv\Scripts\python.exe rt_service.py status
cd ..
```
- `--check` 只跑自检（无未来函数与模拟仓纪律单测），不写产物；`更新题材追踪 --offline` 为零网络离线重建页面（用本地 K 线缓存与归档数据，耗时数十秒到 1~2 分钟）。
- `rt_service.py status` 此时应显示「未运行」（这是正常的，服务默认不自启）。
- 若用户希望开启「交易日 09:25 起每 30 分钟自动出操作信号并驱动模拟仓」，再执行（可选，**只启动本模块、无 HTTP 端口**）：
```powershell
cd theme-track
..\.venv\Scripts\python.exe rt_service.py start
Start-Sleep -Seconds 3
..\.venv\Scripts\python.exe rt_service.py status
cd ..
```
  Windows 下**不要**用 `track.sh`（那是 macOS/Linux 包装）；直接用 `rt_service.py start|status|stop`。
- **不要**运行 `update.py 更新题材追踪`（不带 `--offline`）做联网更新，除非用户明确要求；不要手改 `themes.json` / `catalysts.json` / `calendar.json` / 模拟仓账本。

### 7. 联网更新策略追踪（若网络可用）
```powershell
cd strategy-management
..\.venv\Scripts\python.exe update_all.py all
cd ..
```
- `all` 会拉取最新行情/面板、重算信号并重建页面，可能耗时数分钟；若因网络、代理或数据源失败，记录报错但**不要阻塞后续启动**（第 4 步的快照页面仍可看）。
- 不要修改 `update_all.py` 的更新口径；不要运行重置账本的脚本。

### 8. 启动波段追踪服务（端口 8775）
```powershell
cd point-track
..\.venv\Scripts\python.exe service.py start
Start-Sleep -Seconds 3
..\.venv\Scripts\python.exe service.py status
cd ..
```
- Windows **不要**运行 `.sh` 脚本（`start_track.sh` / `track.sh` 仅 macOS/Linux）；直接用 `service.py`。
- 确认 `status` 显示「追踪服务：运行中 pid=...」。
- 验证本地接口：
```powershell
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8775/status | Select-Object -ExpandProperty Content
```
期望返回 JSON，包含 `"ok": true`（至少能连通且 `bar_dt`/`rounds` 等字段正常）。
- **不要启动 8777 / daily-track**（本仓库没有日内模块）。不要做会重放账本的操作（不要运行 `rebuild_accounts.py`、`recover.sh`、`start_track.sh`、`track.sh recover`）。

### 9. 打开页面并验收
```powershell
Start-Process .\index.html
```
若当前会话无法弹浏览器，就直接把下面地址交给用户：
- 根工作台：`<仓库目录>\index.html`（应显示 **波段追踪、策略追踪、资金追踪、题材追踪** 四个 Tab，无盘中/日内/操作/资产）
- 波段追踪：`http://127.0.0.1:8775/`
- 策略追踪：`<仓库目录>\strategy-management\index.html`
- 底池（按月汇总）：`<仓库目录>\strategy-management\paper\pool.html`
- 资金追踪：`<仓库目录>\fund-track\index.html`（5 个子 Tab：首页 / 模拟仓 / 股指期货 / 被动·国家队 / 对冲·量化）
- 题材追踪：`<仓库目录>\theme-track\index.html`（实时追踪首页 / 模拟仓 / 埋伏雷达等 6 个子 Tab）

验收检查：
1. 根 `index.html` 的脚本 `MODULES` 有 4 项：`波段追踪`、`策略追踪`、`资金追踪`、`题材追踪`。
2. 8775 `/status` 可访问；`service.py status` 显示运行中。
3. `strategy-management/index.html` 有 6 个策略、模拟盘与底池；底池页有按月收益汇总。
4. `fund-track/index.html` 正常显示 5 个子 Tab；`fund-track/update.py --check` 无失败项；`records.json` 中 `rhythm_journal` 历史条目不因重跑而改变。
5. `theme-track/index.html` 正常显示实时追踪首页与模拟仓；`theme-track/update.py --check` 自检 PASS；`theme-track/data/holidays.json` 存在（交易日历自包含，不依赖其他模块）。
6. `theme-track/rt_service.py status` 若已启动则显示运行中；未启动时为「未运行」属正常。
7. 可选：打开 `stock-detail/index.html?code=300394&src=point` 确认指标详情页存在（经 8775 或本地文件均可）。

### 10. 汇报格式
完成后用简短中文汇报：
- 安装路径、Python 版本、`pip install` 是否成功；
- `update_all.py signal` 与 `all` 是否成功（失败附原因）；
- `fund-track/update.py --check` 结果；`theme-track/update.py --check` 与离线重建是否成功；
- 8775 服务状态（运行中/pid）、`/status` 返回摘要；题材 `rt_service.py` 状态（是否启动）；
- 页面入口及验收清单结果；
- 任何未解决的错误或需要用户确认的事项。

**边界**：不要修改用户的其他目录，不要启动不属于本仓库的服务，不要 `git push` / 改远程配置，不要手改生成的 HTML，不要删除 `point-track\data`、`strategy-management\paper`、`strategy-management\index-strategy`、`strategy-management\get-data`、`fund-track\*\*.json`（含 `records.json`）、`theme-track\data` 下的数据。日常命令见仓库 `README.md` 与 `docs\SETUP.md`。

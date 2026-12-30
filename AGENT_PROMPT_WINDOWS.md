# 给 Windows 新 Agent 的提示词（直接复制）

> 使用前把下面第一段的 `<GIT_URL>` 替换成实际仓库地址，然后整段发给新 Agent。

---

你是一名运行在 **Windows（PowerShell）** 上的项目部署助手。请把下面的 `stock-strategy-track` 项目克隆到本地、安装依赖、启动并验收；这是一个只包含「波段追踪」与「策略追踪」两个 Tab 的 A 股本地追踪工作台。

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
- 确认根目录有 `index.html`、`README.md`、`point-track\service.py`、`strategy-management\update_all.py`、`strategy-management\paper\pool.html`、`stock-detail\index.html`。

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

### 5. 联网更新策略追踪（若网络可用）
```powershell
cd strategy-management
..\.venv\Scripts\python.exe update_all.py all
cd ..
```
- `all` 会拉取最新行情/面板、重算信号并重建页面，可能耗时数分钟；若因网络、代理或数据源失败，记录报错但**不要阻塞后续启动**（第 4 步的快照页面仍可看）。
- 不要修改 `update_all.py` 的更新口径；不要运行重置账本的脚本。

### 6. 启动波段追踪服务（端口 8775）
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

### 7. 打开页面并验收
```powershell
Start-Process .\index.html
```
若当前会话无法弹浏览器，就直接把下面地址交给用户：
- 根工作台：`<仓库目录>\index.html`（应只显示 **波段追踪、策略追踪** 两个 Tab，无盘中/日内/资金/操作/资产）
- 波段追踪：`http://127.0.0.1:8775/`
- 策略追踪：`<仓库目录>\strategy-management\index.html`
- 底池（按月汇总）：`<仓库目录>\strategy-management\paper\pool.html`

验收检查：
1. 根 `index.html` 的脚本 `MODULES` 只有 2 项：`波段追踪`、`策略追踪`。
2. 8775 `/status` 可访问；`service.py status` 显示运行中。
3. `strategy-management/index.html` 有 6 个策略、模拟盘与底池；底池页有按月收益汇总。
4. 可选：打开 `stock-detail/index.html?code=300394&src=point` 确认指标详情页存在（经 8775 或本地文件均可）。

### 8. 汇报格式
完成后用简短中文汇报：
- 安装路径、Python 版本、`pip install` 是否成功；
- `update_all.py signal` 与 `all` 是否成功（失败附原因）；
- 8775 服务状态（运行中/pid）、`/status` 返回摘要；
- 页面入口及验收清单结果；
- 任何未解决的错误或需要用户确认的事项。

**边界**：不要修改用户的其他目录，不要启动不属于本仓库的服务，不要 `git push` / 改远程配置，不要手改生成的 HTML，不要删除 `point-track\data`、`strategy-management\paper`、`strategy-management\index-strategy`、`strategy-management\get-data` 下的数据。日常启停命令见仓库 `README.md` 与 `docs\SETUP.md`。

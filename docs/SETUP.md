# stock-strategy-track · 安装与启动手册

> 适用：Windows（主）与 macOS / Linux。只启动 **波段追踪（8775）** 与 **策略追踪（静态）** 两个模块。

## 0. 前置条件

| 项 | 要求 |
|---|---|
| Python | **≥ 3.10**（推荐 3.11 / 3.12） |
| Git | 用于 clone |
| 网络 | 更新行情/策略数据时需要：可访问腾讯行情、指数/中金所等数据源；仅打开已复制快照可离线 |
| 端口 | 波段追踪使用 **8775**；不需要 8777 |

## 1. Windows 安装（PowerShell）

```powershell
git clone <GIT_URL> stock-strategy-track
cd stock-strategy-track

py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 用已有快照验证策略追踪（只重算信号，不重建历史面板）
cd strategy-management
..\.venv\Scripts\python.exe update_all.py signal
cd ..

# 联网更新策略追踪（可选；会拉最新面板）
cd strategy-management
..\.venv\Scripts\python.exe update_all.py all
cd ..

# 启动波段追踪
cd point-track
..\.venv\Scripts\python.exe service.py start
..\.venv\Scripts\python.exe service.py status
cd ..
```

若 `py` 命令不存在，改用 `python` 或 `python3`（确认版本 ≥ 3.10）。

## 2. macOS / Linux 安装

```bash
git clone <GIT_URL> stock-strategy-track && cd stock-strategy-track
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cd strategy-management && python update_all.py signal && cd ..
cd point-track && python service.py start && python service.py status && cd ..
```

macOS/Linux 也可以使用 `./track.sh start|stop|status`（依赖 `scripts/pyfind.sh`）；Windows 直接使用 `python service.py ...`。

## 3. 验收清单

| 检查 | 期望 |
|---|---|
| 根 `index.html` | 只有 **2 个 Tab**：波段追踪、策略追踪；无盘中/日内/资金/操作/资产 |
| `http://127.0.0.1:8775/status` | 返回 JSON，`ok: true`（或至少能连上且 pid 属于本目录服务） |
| `http://127.0.0.1:8775/` | 波段追踪页面，39 只标的、四策略矩阵可见 |
| `point-track/service.py status` | 显示「追踪服务：运行中 pid=...」 |
| `strategy-management/index.html` | 6 个策略 Tab、模拟盘、底池页可见 |
| `strategy-management/paper/pool.html` | 底池页含「按月收益汇总」和「各策略月度收益」 |
| `stock-detail/index.html?code=300394&src=point` | 可打开指标详情页（经 8775 服务或本地文件） |
| `strategy-management/paper/*/summary.json` | 6 个策略目录都有摘要，`as_of` 为快照/更新后的日期 |

## 4. 停止与重启

```powershell
# 波段追踪
cd point-track
..\.venv\Scripts\python.exe service.py stop
..\.venv\Scripts\python.exe service.py restart
..\.venv\Scripts\python.exe service.py status
cd ..

# 策略追踪无常驻服务；需要更新时：
cd strategy-management
..\.venv\Scripts\python.exe update_all.py all
cd ..
```

## 5. 常见问题

| 症状 | 处理 |
|---|---|
| `ModuleNotFoundError: requests/pandas/scipy` | 确认使用的是 `.venv\Scripts\python.exe`，而不是裸 `python` |
| `service.py start` 后页面不动 | 看 `point-track/data/run/service.log`；`service.py status` 是否运行中；确认 8775 未被其他目录副本占用 |
| 端口 8775 被占用 | 先确认占用进程是否是本仓库的 `point-track/service.py`；不是则不要强杀未知进程，改由用户确认后再处理 |
| 策略追踪更新失败 | 先跑 `update_all.py signal`（不重建面板）；`all` 失败多半是网络/数据源/akshare 版本问题，把完整报错反馈给用户 |
| 打开根 `index.html` 空白 | 先确认 `point-track/index.html` 和 `strategy-management/index.html` 存在；波段页需要 8775 服务 |
| 页面时间停在快照日 | 波段：执行 `service.py once` 或 `restart`；策略：执行 `update_all.py all` |

## 6. 安全边界（必读）

- **不要手改** `point-track/index.html`、`strategy-management/index.html`、`overview.html`、`paper/pool.html` 等生成页面；要改内容改生成脚本后重建。
- **不要运行** `point-track/rebuild_accounts.py`、`recover.sh`、`start_track.sh`、`track.sh recover` 等会重放/改写模拟仓账本的脚本，除非用户明确要求回溯。
- 不要启动 `daily-track` / 8777（该模块不在本仓库）。
- 不要删除 `point-track/data/`、`strategy-management/index-strategy/*/data/`、`strategy-management/paper/`、`strategy-management/get-data/data/` 下的数据；这些是离线快照与账本。
- 所有路径用相对仓库根目录或 Python `Path(__file__)` 解析；文档和脚本不要写死机器绝对路径。

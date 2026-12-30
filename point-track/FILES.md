# 文件清单（2026-12-28 四策略版 · 策略4 `fourth` 转正）

> 状态说明：
> - **生产**：运行链条的一部分，改动需谨慎
> - **校验**：不产生页面数据，用于验证正确性
> - **工具**：按需手动调用，不参与自动流程
> - `experiments/` 与 `_removed/` 均为**离线研究或历史留档**，**不被生产代码 import，产物不被 `build.py` 读取**。

---

## 生产（运行链条）

| 文件 | 作用 |
|---|---|
| `track.sh` | 命令行入口：`start` / `stop` / `status` / `once` / `restart` / `guard-status` |
| `start_track.sh` | 启动主入口：体检 → 停服务 → 补行情 →（可选 `--no-rebuild` 跳过）回溯账本 → 起服务 → 校验 |
| `recover.sh` | 一键恢复：体检 → 清理 → 启动 → 跑一轮验证 → 分叉检测 →（仅 `--rebuild` 确认后）重建账本 |
| `service.py` | 后台轮询（默认端口 **8775**，30 分钟一轮）：取数 → 算策略1/2/3/4 信号 → 下单 → 建页；**启动时先执行一轮 `allow_trade=False` 只读启动对齐刷新**（休市重启也立即生成新结构 `pools.json`，不下单、不写周末净值伪点） |
| `build.py` | 页面渲染（`index.html`），被 `service.py` 调用，也可手动 `python3 build.py`；只读取 `backtest.json`、`pools.json`、`watchlist.json` 与 `account_*.json` |
| `guardsvc.py` | 外部看门狗（可选层，当前未常驻运行） |
| `backtest.py` | 回测入口：四策略 `user` / `s2` / `third` / `fourth` 统一走 `bt_tranche` + `plan_for()`；标的 = `watchlist.json`(39) ∪ `backtest_watchlist.json`(77) 去重 = **116 只**（行带 `pool` 布尔）；输出 `data/backtest.json`（含默认区间与 `since1101` 区间、`recommend` 策略1/策略2 Top30） |
| `bt_tranche.py` | 分批 + 时间窗回测引擎（`fracs=[1.0]` 一次买满；分段回测末根估值未来函数已于 2026-12-27 修复为 `ctx["mc"][_end - 1]`） |
| `rebuild_accounts.py` | 重放 bar 重建模拟仓（`START="2026-12-07 10:00"`）：**定向模式 `--only=fourth`（可多键逗号分隔）只归档重写指定账户文件，其它账户一根手指不动**；`--with-cache` 将 `data/run/m30_cache.json` 中晚于本地末根且已收盘的新 bar/daily 追加到历史序列尾部（带重叠价差护栏），用于盘后补当日行情；默认无 `--only` 仍是全量重放模式（会覆盖全部账户，慎用）；`--dry-run` 为纯内存重放，绝不写盘或归档 |
| `fetch_m60.py` | 更新 60min 数据（`third` 策略信号与回测必须同源新鲜） |
| `net_probe.py` | 出网路径自动择优：直连 vs 代理 |

## 校验与体检

| 文件 | 作用 |
|---|---|
| `healthcheck.py` | 项目体检：语法 / 页面数据 / 配置同源 / 死代码 / 未用 import / 静默异常 / 作用域陷阱 / 数据新鲜度 / STATUS 标记 |
| `verify_accounts.py` | 模拟仓严格校验：逐笔复算四本账 `user` / `s2` / `third` / `fourth`（含冷却、防贴顶、ATR止损、`fourth` 成本/峰值相关出场与 16 根冷却）信号、时机、涨跌停、T+1、欠单与持仓合规；支持 `--only=` 过滤；上下文 `_ctx_with_today` 与实盘 `build_ctx` 完全同源（读 `m30_cache.json` 中已收盘的当日 bar，不额外注入 `m15`） |
| `check_consistency.py` | 回测↔实盘一致性：成交时刻可成交性、VWAP/窗口约束、盈亏恒等式、净值点唯一 |
| `diverge_check.py` | 账本分叉检测：磁盘真实账本 vs `rebuild_accounts.py --dry-run --json` 只读重放，零写入 |
| `preflight.py` | 盘前只读体检：服务 / 数据 / 池子 / 账户 / 日历（退出码 0=正常，1=有 ERROR） |
| `cleanup.py` | 废弃文件清理（保护名单含 `account_s2.json` 等现行文件；默认只列清单，`--apply` 执行） |
| `compare_m30ma.py` | 30min MA5/MA20 口径对比辅助工具（非页面运行链） |

## 核心模块（`core/`）

| 文件 | 作用 |
|---|---|
| `strategies.py` | 策略本体：`sig_user`（策略1）、`sig_s2`（策略2 防贴顶+ATR止损，`S2_*`）、`sig_third`（策略3 60min）、`sig_fourth`（策略4 资金流CMF，冻结参数 `FOURTH_*` 与 `fourth_exit_reason`；`pace` 序列缓存在 `ctx['_f4_pace']` 随 ctx 回收，禁止用全局 `id(bars)` 键防串票）；`ENTRY_TIMING` 含 `user`/`s2`/`third`/`fourth` 四键（`user`/`s2`/`fourth` 14:00~14:30 确认2根，`third` 14:00 确认1根）。已删除 `sig_mine` 及全部 `sig_overlap*` 函数。 |
| `signals.py` | 特征矩阵（实时只建必要子集） |
| `indicators.py` | SMA / EMA / MACD / RSI / KDJ / ATR 等基础指标 |
| `account.py` | 模拟仓记账：`ACCOUNTS` 顺序为 `user`（`account_user.json`）→ `s2`（`account_s2.json`）→ `third`（`account_third.json`）→ `fourth`（`account_fourth.json`）；`TRANCHE2_FRAC_BY['fourth']=0.0`（一次买满）；`mark` 净值点按 `ts` 二分有序插入/同 ts 覆盖，杜绝乱序与重复点；T+1、欠单 `sell_pending`、单笔 100 万预算、`entry_atr` 记录、`JOURNAL_ENABLED` 开关（重放时关闭防止重复追加日志） |
| `market_calendar.py` | 交易日 / 交易时段与节假日判断 |
| `limits.py` | 涨跌停判定（板块限制、涨跌停价、封板判定） |

## 数据抓取（`get-data/`）

| 文件 | 作用 |
|---|---|
| `fetch_kline.py` | 行情抓取（新浪 30/60min、腾讯日线、前复权对齐） |
| `fetch_index.py` | 三大指数盘中逐分钟 → `data/index_minute.json` |
| `tx_api.py` | 腾讯实时行情（多域名回退） |
| `net.py` | HTTP 客户端（节流 + 重试，直连） |
| `resolve_watchlist.py` | 名称 → 代码（换池子用） |

## 数据产物

| 路径 | 内容 |
|---|---|
| `data/pools.json` | 当前池子快照：`stocks[i].pools` / `entry` / `sig_today` 含 `user` / `s2` / `third` / `fourth` 四键；HTTP `/pools` 额外附带只读 `accounts`（四本账） |
| `data/backtest.json` | 四策略回测结果（顶层键 `meta, user, s2, third, fourth, params, recommend, since1101`；无 `mine`/`both`/`s13`/`s123`） |
| `backtest_watchlist.json` | 回测扩展标的 77 只（与底池 `watchlist.json` 39 只合并去重 = 116 只，仅回测用、不进底池/实时轮询/模拟仓） |
| `data/account_user.json` | 策略1 · 用户基准模拟仓账本（**文件名保留不变**：一级「操作追踪」`money-management/ideal.py` 读取它作为波段策略1 信号源） |
| `data/account_s2.json` | 策略2 · 5日线防贴顶+ATR止损模拟仓账本（新策略2，持仓记录 `entry_atr`） |
| `data/account_third.json` | 策略3 · 60min 模拟仓账本 |
| `data/account_fourth.json` | 策略4 · 资金流CMF 模拟仓账本（2026-12-28 由 `--only=fourth --with-cache` 定向回溯生成） |
| `data/run/account_*.csv/.log`、`swings_*.csv` | 四策略逐笔成交 CSV、运行流水 LOG 与波段配对明细（与账本 `trades` 逐笔一致） |
| `data/run/m30_cache.json` | 30min 行情缓存 |
| `data/run/service.log` | 服务运行日志 |
| `data/archive/<时间戳>-s123-rebuild/` | 2026-12-27 策略123 切换前的旧账本与旧流水完整归档（含已退役 `account_both.json` 等，仅作历史备份，不被任何代码读取） |
| `data/m60.json` | 60min K 线缓存 |

## 研究目录与历史脚本说明

- `experiments/`：保留纯策略1 / 指标与参数方法类离线研究脚本（如 `ablate_s1.py`、`test_sell_conds.py`、`test_whipsaw.py` 等）；**它们的产物不再被 `build.py` 的任何 Tab 读取**（原 24 个研究区块已从 `build.py` 移除）。
- 依赖已退役 `sig_mine` / `sig_overlap*` 或旧 `backtest.json` 键（`mine`/`both`/`s13`/`s123`）的一次性研究脚本，以及 `compare_variants.py`、旧 `review_s2_block` 系列实验脚本，已**移动归档**到 `_removed/legacy_mine_overlap/`（含其子目录 `experiments/` 与 `point-track/_removed/` 下原有目录），未物理删除，可随时查阅找回。
- 策略挖掘与上线验证脚本在仓库根 `strategy-lab/`（离线研究/对拍目录，生产代码不 import 它；其中 `verify_prod_parity.py` 可复跑生产信号与研究信号逐 bar 对拍）。

## 文档

| 文件 | 内容 |
|---|---|
| `PROJECT.md` | 技术记录：顶部为现行四策略速查（2026-12-28 更新），下方为历次实验与决策历史留档 |
| `CHANGELOG.md` | 按时间正序的变更日志（含每次踩坑记录；最新条目在最后） |
| `FILES.md` | 本文件 |
| `RECOVERY.md` | 故障恢复手册 |
| 根 `docs/策略123接入与回溯对账报告_2026-12-27.md` | 三策略切换、日内策略3 上线、bug 修复与回溯对账的历史交付报告（2026-12-27） |
| 根 `docs/波段策略4CMF转正与四策略布局报告_2026-12-28.md` | 策略4 CMF-Pro 转正接入、回溯对账与四策略双视图布局的交付报告（2026-12-28） |

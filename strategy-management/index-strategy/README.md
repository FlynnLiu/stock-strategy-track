# index-strategy —— 正式策略层

本目录下**每个子目录 = 一个已转正的策略**，由 `update_all.py` 自动发现、
并被汇总进根目录的 `index.html`（**唯一入口**）：

| Tab | 内容 | 生成器 |
| --- | --- | --- |
| **总览**（第一个） | 一屏横比信号/仓位/关键因子/绩效（iframe 内嵌 `overview.html`） | `build_overview.py` |
| **模拟盘**（第二个） | 六户各 10 万，10-01 起逐日跟单（逐笔成交 / 滑点 / 持仓天数） | `paper_sync.py` |
| 各策略 | 单个策略的完整看板 | `build_dashboard.py` |

⚠️ 这几个页面**不属于任何单个策略的 `run.py`** —— 由 `update_all.py` 在
`signal` / `all` 末尾统一重建（`--no-html` 跳过）。新增策略只要目录标准，
三个页面都会自动带上它（顺序由 `TAB_ORDER` 决定，说明文字由 `EDGE_NOTES` 提供）。

---

## 1. 标准内容（新策略照这个写）

| 文件 | 作用 | 谁生成 |
| --- | --- | --- |
| `config.json` | **策略声明**：因子链 + 规则 + 执行口径 + 看板配置。这是唯一的"策略代码"。 | 手工（转正时） |
| `strategy.py` | 薄封装：`load_spec` / `load_panel` / `run` | 复制自其它策略 |
| `run.py` | 入口：`--refresh` / `--no-html` / `--note` | 复制自其它策略 |
| `refresh.py` | 本策略的**数据刷新方式**（指到 `get-data/markets.py` 的哪个市场/模式） | 按策略写 |
| `VALIDATION.md` | 11 项体检 + 区间外四判据 + **保留项** | 转正时写 |
| `CONFLICT_REVIEW.md` | 冲突清仓审查（参数一改就必须复算） | 转正时写 |
| `notes.html` | 口径说明，会渲染进看板 | 转正时写 |
| `TRACKING.md` | 信号追踪日志（**追加式**，人不要手写覆盖） | `run.py` 自动 |
| `index.html` | 自包含看板 | `run.py` 自动 |
| `data/` | `signals / nav / events / metrics / state` | `run.py` 自动 |

⚠️ **改 `config.json` 不要用 `json.dumps` 回写全文** —— 用字符串定点插行，
否则 `report.cards/charts` 的排版与注释会被打乱。

⚠️ **`TRACKING.md` 的头部只在文件不存在时自动写** → 转正换参后**必须手工重建**
（`core.pipeline.tracking_header(spec)`），否则头部口径与正文矛盾。

---

## 2. 现状：6 个正式策略

| 目录 | 标的 | 版本 | 备注 |
| --- | --- | --- | --- |
| `panic-rsi-sse50` | 上证50 | v2.0.0 | 深跌 × 空头拥挤；**本项目唯一「活跃冲突」** |
| `panic-ivr-turnover-hs300` | 沪深300 | v2.0.0 | IV偏斜 × 现货放量 |
| `panic-volume-csi500` | 中证500 | v2.0.0 | 量能 × 基差（首个 OR 卖腿） |
| `panic-volume-a1000` | 中证1000 | **v2.0.0** | 放量择时（**唯一单因子**）；2026-11-23 重探后回归，替换 basis（区间外 2056 天） |
| `panic-vol-revert-kc50` | 科创50 | **v3.0.0** | **量能 OR 动量**（目录名沿用历史 id；2026-10-17 替换） |
| `panic-vol-turn-cyb` | 创业板指 | **v2.2.0** | 量能双共振 + **卖出 2 日确认 + 价格兜底**（2026-11-17 升级：追加「连续2日低于MA60 达15%」兜底腿；10 项体检通过，⑦DSR 0.9466 未过（差 0.0034）） |

★ **一个标的一个正式策略**。中证1000 的历史：
2026-10-17 起曾有两个（放量择时 + 恐慌隐波×基差）→ 10-20 委托方决定**只留 basis**、
volume 归档 → **11-23 以 2023-04-26~2026-09-29 为新挖掘窗重探后，volume 回归（v2.0.0）、
basis 归档**。两次切换的依据都写在各自 `VALIDATION.md` 与 `_retired/README.md`，
**没有改写历史**（J23）。因此 `update_all.py` 汇总表**不再补短名**。

> ⚠️ **`_` 开头的子目录 = 归档**，`update_all.py` 与 `build_dashboard.py` 都显式跳过，
> 不是正式策略，也不参与巡检。

---

## 3. 已知的「不标准」之处（历史遗留，不要照抄）

| 位置 | 情况 | 为何保留 |
| --- | --- | --- |
| `panic-basis-a1000/` | 多出 5 个脚本：`experiments.py` / `robustness.py` / `validation.py` / `transfer.py` / `diagnose.py` | 它是**探针框架成型前**写的，那时「参数网格 / 稳健性 / 体检 / 跨市场 / 归因」都放在策略目录里。现在这些能力分别在 `core/research.py`、`core/validation.py`、`probe/` 里。**保留是为了留住当时的分析上下文**，新策略不应再这样写。 |
| `panic-ivr-turnover-hs300/`、`panic-rsi-sse50/`、`panic-volume-csi500/` | 各多一个 `conflict_review.py` | 同上：当时先在策略目录里试，后来才统一成 `probe/conflict_review.py --strategy <目录名>`。**以 probe 的版本为准**（它支持任意策略、且已修短窗报错）。 |

> 判断标准很简单：**能被 `probe/` 或 `core/` 覆盖的能力，就不要在策略目录里再实现一份。**

---

## 4. 转正清单（把探针冠军变成正式策略）

1. 新建目录 + 写 `config.json`（版本 `x.0.0`）、`strategy.py`、`run.py`、`refresh.py`
2. `python <目录>/run.py` → 生成 `data/` 与 `index.html`
3. 手工重建 `TRACKING.md` 头部
4. 写 `VALIDATION.md`（11 项 + 四判据 + **保留项**）、`notes.html`、
   `CONFLICT_REVIEW.md`（跑 `probe/conflict_review.py --strategy <目录名>`）
5. 注册到 `build_dashboard.py` 的 `TAB_ORDER` 与 `EDGE_NOTES`
   （`build_overview.py` 自动复用这两处，**不用改它**）
6. 更新根 `README.md` 的策略表与 `probe/README.md` 的探针产出表
7. 回归：重跑**全部**策略，确认其它家的 `metrics.json` / `events.csv` 逐字段未变

⚠️ 转正是**替换**还是**追加**，要看清委托原话；追加时**旧策略一字不动**。

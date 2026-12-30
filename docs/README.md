# stock-strategy-track 文档索引

本仓库只包含 **波段追踪（point-track）** 与 **策略追踪（strategy-management）** 两个模块。

## 总览与运维

| 文档 | 内容 |
|---|---|
| [`../README.md`](../README.md) | 项目总览、目录结构、Windows 快速开始、日常命令 |
| [`SETUP.md`](SETUP.md) | 详细安装/启动/验收/故障排查（Windows 优先，兼顾 macOS） |
| [`CONVENTIONS.md`](CONVENTIONS.md) | 双模块的页面生成、端口、数据快照与边界约定 |
| [`../AGENT_PROMPT_WINDOWS.md`](../AGENT_PROMPT_WINDOWS.md) | 给 Windows 新 Agent 的下载/安装/启动提示词 |

## 波段追踪（point-track）

| 文档 | 内容 |
|---|---|
| [`../point-track/PROJECT.md`](../point-track/PROJECT.md) | 波段追踪完整项目说明、四策略口径、历史变更（篇幅较大） |
| [`../point-track/FILES.md`](../point-track/FILES.md) | 目录与文件职责 |
| [`../point-track/RECOVERY.md`](../point-track/RECOVERY.md) | 断线恢复、账本回溯注意事项 |
| [`../point-track/CHANGELOG.md`](../point-track/CHANGELOG.md) | 历史变更记录 |

### 波段研究报告（仅波段相关）

| 文档 | 内容 |
|---|---|
| [`波段量价资金流新策略挖掘研究报告_2026-12-28.md`](波段量价资金流新策略挖掘研究报告_2026-12-28.md) | 策略4 资金流 CMF 的挖掘与验证 |
| [`波段策略4CMF转正与四策略布局报告_2026-12-28.md`](波段策略4CMF转正与四策略布局报告_2026-12-28.md) | 策略4 转正与四策略页面布局 |
| [`波段策略精简与CMF优化验证报告_2026-12-28.md`](波段策略精简与CMF优化验证报告_2026-12-28.md) | 策略精简与 CMF 优化验证 |
| [`波段1430确认根数放宽回测报告_2026-12-29.md`](波段1430确认根数放宽回测报告_2026-12-29.md) | 14:30 确认根数放宽回测 |
| [`布林威廉WRMA3波段策略探测_2026-12-30.md`](布林威廉WRMA3波段策略探测_2026-12-30.md) | 布林威廉（WRMA M=3）波段策略探测 |
| [`波段策略1234与布林威廉共振回测_2026-12-30.md`](波段策略1234与布林威廉共振回测_2026-12-30.md) | 策略 1-4 与布林威廉共振回测 |

## 策略追踪（strategy-management）

| 文档 | 内容 |
|---|---|
| [`../strategy-management/README.md`](../strategy-management/README.md) | 策略追踪完整说明：6 策略、模拟盘、底池、更新流程 |
| [`../strategy-management/core/README.md`](../strategy-management/core/README.md) | 回测引擎与策略配置说明 |
| [`../strategy-management/get-data/README.md`](../strategy-management/get-data/README.md) | 数据层：面板构建、缓存与数据源 |
| [`../strategy-management/index-strategy/README.md`](../strategy-management/index-strategy/README.md) | 6 个指数策略目录说明 |
| [`../strategy-management/paper/README.md`](../strategy-management/paper/README.md) | 模拟盘与底池账本口径 |

> 原始仓库中与波段/策略无关的日内、盘中、资金、操作、资产文档未复制；研究性质的 `strategy-management/probe/`、`point-track/experiments/` 与旧归档目录也未打包（不影响两个模块运行与更新）。

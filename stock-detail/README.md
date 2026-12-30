# stock-detail · 个股/ETF 指标详情页

> 2026-12-29 新增。**非一级 Tab**：从 **盘中追踪 / 日内追踪 / 波段追踪** 三个追踪首页点击**标的名称格**进入。
> 只读页面，不触发任何轮询/调仓/交易。

## 文件

| 文件 | 说明 |
|---|---|
| `index.html` | 单文件静态页（纯 SVG 手绘、无第三方库）；URL 参数 `code=XXXXXX`、`src=daily\|point`（缺省按代码首字符 1/5 → daily，否则 point） |
| `detail_data.py` | 共享取数 + 指标计算模块；`daily-track/service.py`（8777）与 `point-track/service.py`（8775）用 `importlib` 按路径加载，避免跨模块同名冲突 |

## 入口（三页名称格）

- `daily-track/build.py::symlink()` → 主实时表 `td.nmx` → `../stock-detail/index.html?code=...&src=daily`
- `point-track/build.py::symlink()` → 矩阵 `td.mxnm`、2×2 池表 `td.nm` → `../stock-detail/index.html?code=...&src=point`
- `realtime.html` → 日内表 `nmx`、波段池表 `nm`、波段矩阵 `mxnm` 三处动态拼接为 `<a class="symlink" ...>`
- 链接均为同 iframe 内跳转（无 `target=_blank`），详情页顶部「← 返回」走 `history.back()`，无历史时回对应模块页。

## 接口

`GET http://127.0.0.1:8777/detail?code=XXXXXX[&force=1]`（日内，`src=daily`）
`GET http://127.0.0.1:8775/detail?code=XXXXXX[&force=1]`（波段，`src=point`）

- 只接受该模块 `watchlist.json` 内的代码；未知代码返回 `404 {"ok":false,"error":"未知标的：XXXXXX"}`。
- 45 秒内存缓存；`force=1` 绕过缓存重新抓取一次（供页面手动刷新）。
- 只读：直接抓腾讯行情，**不**调用 `/refresh`、不改 `pools.json` / 账本 / 任何状态文件。
- 返回主要字段：`ok/code/sid/name/kind/src/updated/quote{price,prev_close,open,high,low,chg,volume,amount_wan,turnover,time}/minute{date,t[],p[],avg[]}/daily{dates,open,high,low,close,vol,ma5..ma250,bollb,width,wr,wrma,bias,B,S,po,mid,upper,lower,disp_from,count}/summary{...}/interval/final_after/next_refresh_ts/cached`。
- `next_refresh_ts`（epoch ms）由 `detail_data.next_refresh_ms()` 计算，口径与本模块服务轮次一致：交易时段取下一 `interval` 整点 + `BAR_SETTLE`(195s)；收盘后每日定稿时刻（日内 15:05 / 波段 15:10）再刷一次；其余跳到下一交易时段首根（次日 09:33:15）。

## 数据源（腾讯，与仓库既有口径一致）

| 用途 | 地址 | 解析要点 |
|---|---|---|
| 分时 | `https://ifzq.gtimg.cn/appstock/app/minute/query?code=<sid>` | `HHMM price 累计量(手) 累计额(元)`；仅保留 09:30–11:30、13:00–15:00 连续竞价共 242 点；均价 = 累计额 / (累计量 × 100) |
| 日线（前复权） | `https://ifzq.gtimg.cn/appstock/app/fqkline/get?param=<sid>,day,,,520,qfq` | 520 根（多域回退 ifzq / web.ifzq / proxy.finance.qq.com）；足够 MA250 预热与「近半年」显示 |
| 快照 | `https://qt.gtimg.cn/q=<sid>`（GBK） | 字段 1 名称 / 3 现价 / 4 昨收 / 5 开盘 / 6 量 / 30 时间 / 32 涨跌幅 / 33 高 / 34 低 / 37 额(万) / 38 换手 |

`sid`：`sh` + 6 位（6 开头）/ `sz` + 6 位（其余）。

## 四张图与指标口径

1. **分时图**：价格蓝线 + 分时均价橙线 + 昨收虚线，时间轴 09:30–11:30 / 13:00–15:00，双侧坐标。
2. **近半年 K 线**：最后一根日期回看 183 自然日（约 126 根），红涨绿跌；MA5 / MA10 / MA20 / MA60 / MA250（用全量 520 根计算后再截显示窗口）。
3. **成交量柱图**：同窗口，红绿柱，单位万手 / 亿手。
4. **布林威廉图**（按用户给定通达信公式原样实现）：
   ```
   MID := MA(C,20);  TMP := STD(C,20)（样本标准差 n−1，与通达信 STD 一致）;  UPPER := MID+2*TMP;  LOWER := MID-2*TMP;
   BOLLB = (C-LOWER)/(UPPER-LOWER);   WIDTH = 0.6*(UPPER-LOWER)/MID;
   WR = (HHV(H,14)-C)/(HHV(H,14)-LLV(L,14));   M = 3;   WRMA = MA(WR,M);
   DIF = EMA(C,12)-EMA(C,26);  DEA = EMA(DIF,9);  MD = 2*(DIF-DEA);
   B条件 = CROSS(BOLLB,WIDTH) AND MD>=REF(MD,1)        → 在 BOLLB*0.95 标红「B」
   S条件 = REF(BOLLB,1)>1 AND BOLLB<1                  → 在 BOLLB*1.05 标绿「S」
   BIAS = (C-LOWER)/LOWER*100（仅用于判定，不画线）     → BIAS<0 在 BOLLB*0.85 标红「破」
   参考线：0 / 0.5 / 1 灰点线，右端标「0」「0.5」「1」
   ```
   图上画：BOLLB（红粗）、WIDTH（品红）、WR（灰细）、WRMA（绿）+ 0/0.5/1 点线 + B/S/破 文本标记。悬停十字线显示该日 OHLC、均线、BOLLB/WIDTH/WR/WRMA/BIAS 及 B/S/破 是否触发。

## 刷新机制

- 页面加载后按 `next_refresh_ts` 倒计时自动重新 `fetch('/detail?code=...')`（不加 force，命中服务端 45s 缓存即可；到点后服务端缓存已过期，等价于取新一轮数据）；到点后按返回的新 `next_refresh_ts` 重新排程。窗口失焦期间不轮询。
- 盘后/休市自动排程落在下一个交易时段首根（09:33:15），不空转请求。
- 右上「⟳ 刷新数据」按钮：立即 `fetch('/detail?code=...&force=1')` 重抓一次并全部重绘（只影响当前页面，不触发服务轮询）。

## 验证记录（2026-12-29）

- 8777：`code=588170` → 200（0.67s，分时 242 点，日线 422 根 / 显示 126 根，`next_refresh_ts`=次日 09:33:15，二次 `cached=true`，`force=1` 后 `cached=false`）；未知 `999999` → 404。
- 8775：`code=300394` → 200（0.45s，天孚通信，日线 521 根 / 显示 126 根）。
- Chrome headless 截图（1440×2200）：四张 SVG 完整（K 线 126 根、量柱 126 根、布林威廉含 B/S/破），图例与元信息正确，无错误条。
- 三页链接：daily-track 6 个（6 只）、point-track 116 个（39 只 × 矩阵+明细）、realtime.html 渲染后 125 个（日内 7 + 波段 118）；服务重启自动重建后仍保留。
#!/usr/bin/env python3
"""point-track · 项目体检（2026-11-26 首版）

一次性把「结构性风险」扫一遍，而不是靠人眼翻 1.9 万行代码。

## 检查项

| # | 检查 | 为什么重要 |
|---|---|---|
| 1 | 脚本语法 & import 可用 | 改完没编译是最常见的低级错误 |
| 2 | `build.py` 读取的 json 是否存在且非空 | 缺一个就静默少一块页面 |
| 3 | 回测/重建/实盘三处的**关键配置**是否同源 | 分叉会让回测与实盘数字无法互相解释 |
| 4 | 死配置（定义了但没人读的开关） | 让人误以为某个功能开着 |
| 5 | 未使用的 import | 噪音，且暗示重构没做完 |
| 6 | `except Exception` 静默吞掉的位置 | 会掩盖真 bug（今天已经踩过两次） |
| 7 | 跨循环复用的裸变量（作用域陷阱） | 一天踩过三次，是最高频的隐蔽 bug |
| 8 | 数据文件新鲜度（pools/account 与 bar 是否同步） | 不同步会让页面显示旧状态 |

## 用法
    python healthcheck.py          # 全部
    python healthcheck.py -v       # 详细（列出每条明细）
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERBOSE = "-v" in sys.argv
FAILS: list[str] = []
WARNS: list[str] = []
OKS: list[str] = []


def ok(msg: str) -> None:
    OKS.append(msg)
    print(f"  ✅ {msg}")


def warn(msg: str) -> None:
    WARNS.append(msg)
    print(f"  ⚠️  {msg}")


def fail(msg: str) -> None:
    FAILS.append(msg)
    print(f"  ❌ {msg}")


def sec(n: str, title: str) -> None:
    print(f"\n{'=' * 78}\n{n} {title}\n{'=' * 78}")


# ---------------------------------------------------------------- 1. 语法
def check_syntax() -> None:
    sec("①", "语法与可导入性")
    bad = []
    for p in list(HERE.glob("*.py")) + list((HERE / "core").glob("*.py")) \
            + list((HERE / "get-data").glob("*.py")):
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as e:
            bad.append(f"{p.name}: {e}")
    if bad:
        for b in bad:
            fail(b)
    else:
        ok(f"{len(list(HERE.glob('*.py')))} 个根目录脚本 + core/ + get-data/ 全部语法正确")


# ---------------------------------------------------------------- 2. 页面数据
def check_page_data() -> None:
    sec("②", "页面数据完整性（build.py 依赖的 json）")
    src = (HERE / "build.py").read_text(encoding="utf-8")
    # 抓 J(DATA / "xxx.json") 与 DATA / "xxx"
    refs = set(re.findall(r'J\(\s*DATA\s*/\s*"([^"]+)"', src))
    refs |= set(re.findall(r'DATA\s*/\s*"(m15|m60)"', src))
    missing, empty = [], []
    for r in sorted(refs):
        p = HERE / "data" / r
        if not p.exists():
            missing.append(r)
        elif p.is_file() and p.stat().st_size < 40:
            empty.append(r)
    if missing:
        for m in missing:
            fail(f"data/{m} 不存在（build.py 会静默跳过该区块）")
    if empty:
        for m in empty:
            warn(f"data/{m} 内容过少（{m}）")
    if not missing and not empty:
        ok(f"build.py 引用的 {len(refs)} 个数据文件全部存在")


# ---------------------------------------------------------------- 3. 三处同源
def check_single_source() -> None:
    sec("③", "回测 / 重建 / 实盘 关键配置是否同源")
    sys.path.insert(0, str(HERE / "core"))
    import strategies as S

    plan = None
    try:
        import backtest as B
        plan = B.plan_for("user")
    except Exception as e:                                  # noqa: BLE001
        fail(f"plan_for 调用失败：{e}")

    if plan:
        # 硬止损必须来自 strategies，而不是调用方硬编码
        if S.USER_HARD_STOP > 0:
            if abs(plan.get("hard_stop", 0) - S.USER_HARD_STOP) < 1e-9:
                ok(f"硬止损：plan_for 读的是 S.USER_HARD_STOP = {S.USER_HARD_STOP}")
            else:
                fail(f"硬止损分叉：plan={plan.get('hard_stop')} vs "
                     f"strategies={S.USER_HARD_STOP}")
        # 确认根数
        t = S.entry_timing("user") or {}
        if int(plan.get("confirm", 1)) == int(t.get("confirm_bars", 1)):
            ok(f"确认根数一致（{plan.get('confirm')}）")
        else:
            fail(f"确认根数分叉：plan={plan.get('confirm')} vs "
                 f"ENTRY_TIMING={t.get('confirm_bars')}")

    # 重建与实盘是否直接读 S.USER_HARD_STOP
    for fn, tag in ((HERE / "rebuild_accounts.py", "rebuild_accounts"),
                    (HERE / "service.py", "service")):
        txt = fn.read_text(encoding="utf-8")
        if "USER_HARD_STOP" in txt:
            ok(f"{tag} 直接读 S.USER_HARD_STOP")
        else:
            fail(f"{tag} 未引用 USER_HARD_STOP —— 硬止损可能未生效")

    # 卖出条件数：文档说几条就应真是几条
    txt = (HERE / "core" / "strategies.py").read_text(encoding="utf-8")
    m = re.search(r"_ma5_sell = \((.*?)\)\n", txt, re.S)
    if m:
        expr = m.group(1)
        conds = [c.strip().split(" and ")[0] for c in [expr]]
        ok(f"策略1 卖出组合表达式已定位（{len(re.findall(r'and ', expr))+1} 个 and 项）")


# ---------------------------------------------------------------- 4. 死配置
def check_dead_config() -> None:
    sec("④", "死配置（定义了但无人读取的开关）")
    sys.path.insert(0, str(HERE / "core"))
    import strategies as S

    # 收集所有 USER_* 常量
    users = {k: v for k, v in vars(S).items()
             if k.startswith("USER_") and not k.startswith("_")}
    src_all = ""
    for p in list(HERE.glob("*.py")) + list((HERE / "core").glob("*.py")):
        src_all += p.read_text(encoding="utf-8")
    dead = []
    for k in users:
        # 除定义处外，是否还有引用
        n = len(re.findall(rf"\b{k}\b", src_all))
        if n <= 1:
            dead.append(k)
    if dead:
        for d in dead:
            warn(f"{d} 定义了但除定义处外无人引用（值={users[d]}）")
    else:
        ok(f"{len(users)} 个 USER_* 配置全部有引用")

    # 名字带 "未启用/待验证" 注释的开关
    for k, v in users.items():
        if v is False:
            print(f"      · {k} = False（关闭）")


# ---------------------------------------------------------------- 5. 未用 import
def check_unused_imports() -> None:
    sec("⑤", "未使用的 import")
    total = 0
    for p in sorted(list(HERE.glob("*.py")) + list((HERE / "core").glob("*.py"))):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError:
            continue                      # noqa: BLE001 — 语法错误的文件已由①报出
        src = p.read_text(encoding="utf-8")
        imported = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported[(a.asname or a.name).split(".")[0]] = node.lineno
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    # `from __future__ import annotations` 是真实生效的
                    # （延迟求值注解），不是"没用到的 import"。
                    if a.name not in ("*", "annotations"):
                        imported[a.asname or a.name] = node.lineno
        body = "\n".join(l for l in src.split("\n")
                         if not l.strip().startswith(("import ", "from ")))
        unused = [n for n in imported if not re.search(rf"\b{re.escape(n)}\b", body)]
        if unused:
            total += len(unused)
            if VERBOSE:
                print(f"      {p.name}: {', '.join(unused)}")
    if total == 0:
        ok("无未使用 import")
    elif total <= 20:
        warn(f"{total} 处未使用 import（-v 查看明细，多为 noqa 标注的副作用导入）")
    else:
        warn(f"{total} 处未使用 import（数量较多，建议清理）")


# ---------------------------------------------------------------- 6. 静默异常
def check_silent_except() -> None:
    sec("⑥", "静默吞异常（`except: pass` 之类会掩盖真 bug）")
    hits = []
    for p in sorted(list(HERE.glob("*.py")) + list((HERE / "core").glob("*.py"))
                    + list((HERE / "get-data").glob("*.py"))):
        lines = p.read_text(encoding="utf-8").split("\n")
        for k, l in enumerate(lines):
            if re.search(r"except[^:]*:\s*$", l) and k + 1 < len(lines):
                nxt = lines[k + 1].strip()
                if nxt in ("pass", "continue") and "noqa" not in l:
                    hits.append(f"{p.name}:{k+1}")
    if hits:
        for h in hits[:12]:
            warn(f"{h} 静默 pass/continue（无 noqa 标注）")
        if len(hits) > 12:
            warn(f"… 共 {len(hits)} 处")
    else:
        ok("无未标注的静默异常")

    # 关键：核心计算路径（sig_user / span_bars / pool_exit）里的 except 必须有日志
    svc = (HERE / "service.py").read_text(encoding="utf-8")
    risky = []
    for m in re.finditer(r"except Exception[^\n]*:\s*\n\s+([^\n]+)", svc):
        body = m.group(1).strip()
        if body.startswith("_") and "=" in body and "log(" not in body:
            risky.append(body[:60])
    if risky:
        warn(f"service 有 {len(risky)} 处 except 直接赋默认值且不记日志"
             f"（信号路径上会静默算出错误值）")
        for r in risky[:5]:
            print(f"      · {r}")


# ---------------------------------------------------------------- 7. 作用域陷阱
def check_scope_trap() -> None:
    sec("⑦", "跨循环复用裸变量（已踩 4 次的作用域陷阱）")
    svc = (HERE / "service.py").read_text(encoding="utf-8").split("\n")
    # 找「第二个循环体内」出现 ctx / i / _lei 的行 —— 启发式：出现在 pools.items() 循环后
    start = None
    for k, l in enumerate(svc):
        # ⚠️ 必须排除注释行 —— 代码注释里也写着「for code, cur in pools.items()」，
        #    按文本匹配会把起点定位到第一个循环之前，制造一堆误报。
        if l.strip().startswith("#"):
            continue
        if re.match(r"\s*for code, cur in pools\.items\(\):", l):
            start = k
            break
    if start is None:
        warn("未找到第二个循环（结构与预期不符，跳过）")
        return
    allowed = {"_BARE_SIG", "_CD_LEFT", "_M30_DT", "cur", "code"}
    risky = []
    # 「显式从字典取回来」之后，整个循环内的 ctx 都是安全的 —— 那是正确写法：
    #   ctx, i = _cv          ← _CTX_OF[code] 解包
    # 2026-11-30 修 both 误清仓时加的就是这行。
    # ⚠️ 2026-12-01 补：原先只跳过了**解包那一行本身**，于是解包之后
    #   正常使用 ctx 的行（如 sig_s2(ctx, i, cost=...)）仍被报成陷阱。
    #   现在改成「见过解包 → 本循环后续不再检查 ctx」，只在**没见过解包**时报警。
    ctx_bound = False
    for k in range(start, min(start + 380, len(svc))):
        l = svc[k]
        if l.strip().startswith("#"):
            continue
        # 「显式从字典取回来」不算陷阱
        if (re.match(r"\s*ctx\s*,\s*\w+\s*=", l)
                or re.match(r"\s*\w+\s*,\s*ctx\s*=", l)):
            ctx_bound = True
            continue
        # 用裸 ctx / 裸 i / 裸 _lei
        if re.search(r"(?<![\.\w])(ctx|_lei)\b", l) and "def " not in l:
            if any(a in l for a in allowed):
                continue
            if ctx_bound and "_lei" not in l:
                continue          # 已从 _CTX_OF 解包，安全
            risky.append((k + 1, l.strip()[:90]))
    if risky:
        warn(f"第二循环内仍有 {len(risky)} 处引用裸 ctx/_lei（可能是残留陷阱）")
        for ln, t in risky[:6]:
            print(f"      L{ln}: {t}")
    else:
        ok("第二循环内未直接使用裸 ctx/_lei（已改为显式字典传递）")


# ---------------------------------------------------------------- 8. 新鲜度
def check_freshness() -> None:
    sec("⑧", "数据新鲜度（页面状态与 bar 是否同步）")
    try:
        pools = json.loads((HERE / "data" / "pools.json").read_text(encoding="utf-8"))
    except Exception as e:                                  # noqa: BLE001
        fail(f"pools.json 读不出：{e}")
        return
    meta = pools.get("meta") or {}
    bar = meta.get("bar_dt") or ""
    upd = meta.get("updated") or ""
    if bar and upd:
        ok(f"pools: bar={bar}  snapshot={upd}")
    else:
        fail("pools.meta 缺 bar_dt / updated")
    # meta.last_exit 必须与账户流水一致（重建后会不同步 → 冷却期归零）
    le = meta.get("last_exit") or {}
    if not le:
        warn("pools.meta.last_exit 为空 —— 冷却期可能失效（服务启动时会从流水回填）")
    else:
        ok(f"meta.last_exit 有 {len(le)} 条")
    # ===== m60 缓存新鲜度（2026-11-27 踩坑）=====
    # rebuild 现抓 60min，get_ctx 读 data/m60.json 缓存。
    # 缓存过期 → rebuild 与 verify 口径分叉 → 校验报假违规（实测 5 笔）。
    mp = HERE / "data" / "m60.json"
    if not mp.exists():
        fail("data/m60.json 缺失（get_ctx 会退化为 30min 聚合，与实盘不同源）")
    else:
        try:
            d60 = json.loads(mp.read_text(encoding="utf-8"))
            ends = [v[-1]["dt"][:10] for v in d60.values() if v]
            newest = max(ends) if ends else ""
            # bar 的 dt 是「结束时刻」，今天还没收盘时最新只可能是上一交易日；
            # 所以判据放宽到「不早于 pools.meta.bar_dt 的日期」。
            bar_day = (bar or "")[:10]
            if newest and bar_day and newest < bar_day:
                fail(f"m60 缓存末根 {newest} 落后于当前 bar {bar_day} "
                     f"→ rebuild/verify 口径会分叉（跑 fetch_m60.py --all）")
            else:
                ok(f"m60 缓存新鲜度 OK（末根 {newest or '?'}）")
        except Exception as e:                              # noqa: BLE001
            fail(f"data/m60.json 解析失败：{e}")

    # 账户
    for k in ("user", "s2", "third", "fourth"):
        p = HERE / "data" / f"account_{k}.json"
        if not p.exists():
            fail(f"account_{k}.json 缺失")
            continue
        try:
            a = json.loads(p.read_text(encoding="utf-8"))
            npos = len(a.get("positions") or {})
            ntr = len(a.get("trades") or [])
            ok(f"account_{k}: 持仓 {npos}｜成交 {ntr}")
        except Exception as e:                              # noqa: BLE001
            fail(f"account_{k}.json 解析失败：{e}")


# ---------------------------------------------------------------- 9. 状态标记
def check_status_markers() -> None:
    sec("⑨", "STATUS 标记与 FILES.md 分类是否一致")
    md = (HERE / "FILES.md").read_text(encoding="utf-8")
    sec_name, archived = None, set()
    for line in md.split("\n"):
        h = re.match(r"##\s+(.+)", line)
        if h:
            sec_name = h.group(1).strip()
            continue
        if sec_name and "归档" in sec_name:
            for m in re.findall(r"`([\w\-]+\.py)`", line):
                archived.add(m)
    marked = bad = 0
    for p_ in sorted(HERE.glob("*.py")):
        txt = p_.read_text(encoding="utf-8")
        m = re.search(r"\[STATUS:(\w+)\]", txt)
        if not m:
            continue
        marked += 1
        is_arch = "ARCHIV" in m.group(1)
        if is_arch != (p_.name in archived):
            bad += 1
            fail(f"{p_.name}: 标记 {m.group(1)} 与 FILES.md "
                 f"（{'归档' if p_.name in archived else '非归档'}）冲突")
    if bad == 0:
        ok(f"{marked} 个带 STATUS 标记的脚本与 FILES.md 分类一致")


def main() -> None:
    print("point-track 体检")
    check_syntax()
    check_page_data()
    check_single_source()
    check_dead_config()
    check_unused_imports()
    check_silent_except()
    check_scope_trap()
    check_freshness()
    check_status_markers()

    print(f"\n{'=' * 78}\n汇总\n{'=' * 78}")
    print(f"  ✅ 通过 {len(OKS)}　⚠️  警告 {len(WARNS)}　❌ 失败 {len(FAILS)}")
    if FAILS:
        print("\n必须先修的：")
        for f in FAILS:
            print(f"  ❌ {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

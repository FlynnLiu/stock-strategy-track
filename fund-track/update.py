#!/usr/bin/env python3
"""fund-track（资金追踪）更新入口 —— 包含 3 个数据子模块（天级别）+ 1 个综合首页（共 4 个子 Tab，首页排首位默认展示）。

更新执行顺序（页面展示顺序为「首页 / 股指期货 / 被动·国家队 / 对冲·量化」）：
    1. index-futures  股指期货
    2. etf-flow       被动 / 国家队
    3. basis          对冲 / 量化
    4. home           首页（衍生品资金/机构方向综合解读，基于以上最新数据生成）

唯一总口令（2026-12-27 起）：
    「更新资金追踪」 = 依次更新以上 4 个子模块的数据并重建各自页面与汇总页（首页最后生成）。

用法：
    python update.py 更新资金追踪      # 推荐：一次更新全部 4 个子模块（含首页）
    python update.py all               # 等价于「更新资金追踪」（all 含以上全部 4 个模块）
    python update.py 更新股指期货      # 只更新单个子模块（股指期货 / ETF资金 / 基差）
    python update.py --check           # 巡检：数据最新日期 / 页面是否滞后（不取数、不联网）
    python update.py --list            # 列出保留模块与口令
    python update.py all --dry-run     # 预演：只打印将执行的步骤，不取数不写盘

防口令串台约定（2026-12-27 用户重定义）：
    「更新今日数据」「更新数据」在本仓库已归属【操作追踪 money-management】，
    本脚本显式拒绝这两个词并给出提示，杜绝误刷资金追踪或漏刷操作追踪。
    本模块不再包含周级别模块（外资北向 / 产业资本 / 杠杆资金 / 集中度 / 解禁均已移除）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# ══════════════════════════════════════════════════════════════════════
# 模块注册表（5 个：顺序 = 更新执行顺序；汇总页 Tab 展示顺序由 build_page.MODULE_META 定义）
#   ⚠️ 档位统一为 daily（天级别）。展示顺序 = build_page.MODULE_META（home 在首位），
#     执行顺序 = 本表键序（home 在最后），`summary_order()` 按展示顺序校验。
# ══════════════════════════════════════════════════════════════════════
MODULES = {
    "index-futures": {
        "label": "股指期货", "cmd": "更新股指期货", "tier": "daily",
        "data": "index-futures/futures_all.json", "latest": ("daily", -1, "date"),
        "extra_data": ["index-futures/history.json"],
        "steps": [["get-data/fetch_main_table.py"],
                  ["get-data/fetch_inst_history.py"],
                  ["index-futures/gen_html.py"]],
        "verify": [["get-data/verify_cffex_raw.py", "--all"]],
    },
    "etf-flow": {
        "label": "被动/国家队", "cmd": "更新ETF资金", "tier": "daily",
        "data": "etf-flow/snapshot.json", "latest": ("daily", -1, "date"),
        "steps": [["get-data/fetch_etf_flow.py"],
                  ["etf-flow/gen_html.py"]],
    },
    "basis": {
        "label": "对冲/量化", "cmd": "更新基差", "tier": "daily",
        "data": "basis/history.json", "latest": ("daily", -1, "date"),
        "steps": [["get-data/fetch_basis.py"],
                  ["basis/gen_html.py"]],
    },
    # 首页（第 4 个子模块）故意放在 MODULES 末尾：
    #   · MODULES 的键顺序 = 「更新执行顺序」（首页必须最后跑，才能读到刚更新的 basis/history.json 与 etf-flow/snapshot.json）；
    #   · 汇总页 Tab 展示顺序由 build_page.MODULE_META 决定（首页排第 1 位、默认展示），summary_order() 按 MODULE_META 校验。
    "home": {
        "label": "首页", "cmd": "更新资金首页", "tier": "daily",
        "data": "home/analysis.json", "latest": ("daily", -1, "date"),
        "extra_data": ["home/panel.json"],
        "steps": [["get-data/fetch_deriv_panel.py"],
                  ["home/gen_html.py"],
                  ["sim-portfolio/gen_html.py"]],
    },
    # 模拟仓（各指数逐日预判落盘与复盘）：单独更新时自包含重算；首页更新也会顺带幂等同步它。
    # 执行顺序放在数据模块之后，保证独立运行时 records.json → summary.json → index.html 依次刷新。
    "sim-portfolio": {
        "label": "模拟仓", "cmd": "更新模拟仓", "tier": "daily",
        "data": "sim-portfolio/summary.json", "latest": ("daily", -1, "date"),
        "extra_data": ["sim-portfolio/records.json"],
        "steps": [["sim-portfolio/gen_html.py"]],
    },
}

TIER_LABEL = {"daily": "天级别"}
TIERS = {"daily": list(MODULES)}

ALIASES = {
    # 总口令：「更新资金追踪」
    "更新资金追踪": "all", "资金追踪": "all", "更新资金追踪数据": "all",
    "all": "all", "全部": "all",
}
for _k, _v in MODULES.items():
    ALIASES[_k] = _k
    ALIASES[_v["label"]] = _k
    ALIASES[_v["cmd"]] = _k
    ALIASES[_v["cmd"][2:]] = _k
# 兼容原标签带斜杠写法
ALIASES["被动 / 国家队"] = "etf-flow"
ALIASES["对冲 / 量化"] = "basis"
ALIASES["被动国家队"] = "etf-flow"
ALIASES["对冲量化"] = "basis"
ALIASES["首页/资金方向"] = "home"
ALIASES["资金首页"] = "home"
ALIASES["首页资金方向"] = "home"
ALIASES["更新资金模拟仓"] = "sim-portfolio"
ALIASES["资金模拟仓"] = "sim-portfolio"

# 已改归其他一级模块的旧口令 → 显式拦截提示
REJECTED_ALIASES = {
    "更新今日数据": "「更新今日数据」现归【操作追踪 money-management】（与「更新操作」等价）。\n"
                    "   若要更新资金追踪全部子模块（含首页），请使用口令「更新资金追踪」：python update.py 更新资金追踪",
    "今日数据": "同上：「更新今日数据」归操作追踪；资金追踪请用「更新资金追踪」。",
    "更新数据": "「更新数据 / 更新今日数据」在本仓库已不指向资金追踪（易与操作追踪串台）。\n"
                "   更新资金追踪请明确使用口令「更新资金追踪」（含首页）：python update.py 更新资金追踪",
    "更新全量数据": "资金追踪为 3 个数据子模块 + 1 个综合首页，不再分天/周两档；请使用「更新资金追踪」（python update.py 更新资金追踪）。",
    "更新周级别": "周级别 5 个子模块（北向/产业资本/杠杆/集中度/解禁）未恢复，资金追踪仅有 3 个子模块。",
}


def dig(obj, spec):
    for k in spec or ():
        if isinstance(k, int):
            if not isinstance(obj, (list, tuple)):
                return None
            n = len(obj)
            if (k < 0 and n < -k) or (k >= 0 and n <= k):
                return None
            obj = obj[k]
        else:
            if not isinstance(obj, dict):
                return None
            obj = obj.get(k)
        if obj is None:
            return None
    return obj


def pad(s, width):
    s = str(s)
    w = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    return s + " " * max(1, width - w)


def data_files(key):
    m = MODULES[key]
    return [ROOT / p for p in [m["data"], *(m.get("extra_data") or [])]]


def sync_summary(dry=False):
    """把汇总页 `index.html` 的 tier 字段与 sub 中「数据截至 YYYY-MM-DD」对齐到数据文件最新日期。"""
    path = ROOT / "index.html"
    if not path.exists():
        return []
    src = path.read_text(encoding="utf-8")
    changed = []
    for key, m in MODULES.items():
        pat = re.compile(
            r"(?P<head>id:\s*'" + re.escape(key) + r"',\s*)"
            r"(?:(?P<oldtier>tier:\s*'[^']*',)(?P<sep>\s*))?"
            r"(?P<mid>.*?sub:\s*')(?P<sub>[^']*)'", re.S)
        latest, *_ = module_status(key)

        def fix(mo):
            new = mo.group("sub")
            if latest:
                new = re.sub(r"((?:数据截至|基准日)\s*)\d{4}-\d{2}-\d{2}",
                             r"\g<1>" + str(latest)[:10], new)
            if re.match(r"^[🟢🔵]\s*[天周]级别\s*·\s*", new):
                new = re.sub(r"^[🟢🔵]\s*[天周]级别\s*·\s*", "🟢 天级别 · ", new)
            else:
                new = "🟢 天级别 · " + new
            sep = mo.group("sep") or " "
            return f"{mo.group('head')}tier: 'daily',{sep}{mo.group('mid')}{new}'"

        out = pat.sub(fix, src, count=1)
        if out != src:
            changed.append(key)
            src = out
    if changed and not dry:
        path.write_text(src, encoding="utf-8")
    return changed


def summary_order():
    # 页面 Tab 顺序以 build_page.MODULE_META 为准（首页在第 1 位）；
    # 而更新执行顺序为 list(MODULES)（首页在最后，先更新数据模块再算首页）。
    try:
        import build_page
        want = [m["id"] for m in build_page.MODULE_META]
    except Exception:
        want = list(MODULES)
    path = ROOT / "index.html"
    if not path.exists():
        return [], want, False
    src = path.read_text(encoding="utf-8")
    body = re.search(r"var\s+MODULES\s*=\s*\[(.*?)\n\s*\];", src, re.S)
    if not body:
        return [], want, False
    got = re.findall(r"id:\s*'([^']+)'", body.group(1))
    return got, want, got == want


def module_status(key):
    m = MODULES[key]
    dpath = ROOT / m["data"]
    ppath = ROOT / m["data"].rsplit("/", 1)[0] / "index.html"
    latest = None
    if dpath.exists():
        try:
            latest = dig(json.loads(dpath.read_text(encoding="utf-8")), m.get("latest"))
        except (OSError, json.JSONDecodeError):
            latest = None
    stale = False
    if ppath.exists():
        pty = ppath.stat().st_mtime
        stale = any(ftp.exists() and pty < ftp.stat().st_mtime for ftp in data_files(key))
    else:
        stale = True
    return latest, dpath, ppath, stale


def ts(path):
    if not path.exists():
        return "--"
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M")


def print_table(keys):
    print(pad("模块", 16) + pad("目录", 16) + pad("数据最新", 13)
          + pad("数据更新", 13) + pad("页面生成", 13) + "状态")
    print("─" * 100)
    for k in keys:
        m = MODULES[k]
        latest, dpath, ppath, stale = module_status(k)
        flags = []
        if not dpath.exists():
            flags.append("❌ 无数据文件")
        if stale:
            flags.append("⚠️ 页面滞后或缺失，需跑 gen_html.py")
        print(pad(m["label"], 16) + pad(k, 16) + pad(latest or "--", 13)
              + pad(ts(dpath), 13) + pad(ts(ppath), 13)
              + ("；".join(flags) or "✅"))


def run_steps(key, dry=False, verify=False):
    m = MODULES[key]
    steps = list(m["steps"]) + (list(m.get("verify") or []) if verify else [])
    print(f"\n{'═' * 84}\n▶ {m['label']}（{key}）｜{len(steps)} 步\n{'═' * 84}", flush=True)
    t0 = time.time()
    for i, argv in enumerate(steps, 1):
        pretty = " ".join(argv)
        print(f"[{i}/{len(steps)}] $ {sys.executable} {pretty}", flush=True)
        if dry:
            continue
        r = subprocess.run([sys.executable, str(ROOT / argv[0]), *argv[1:]],
                           cwd=ROOT, text=True)
        if r.returncode != 0:
            print(f"❌ 第 {i} 步失败（退出码 {r.returncode}），已中止 {m['label']}", flush=True)
            return False
    if not dry:
        print(f"✅ {m['label']} 完成，用时 {time.time() - t0:.1f}s", flush=True)
    return True


def resolve(token):
    t = token.strip()
    if t in REJECTED_ALIASES:
        sys.exit("⛔ 口令防串台拦截：\n   " + REJECTED_ALIASES[t])
    if t not in ALIASES:
        sys.exit(f"❌ 未知模块或口令：{t}\n   可用口令：更新资金追踪（全部4个，含首页）/ 更新资金首页 / 更新股指期货 / 更新ETF资金 / 更新基差")
    v = ALIASES[t]
    if v == "all":
        return list(MODULES)
    return [v]


def main():
    ap = argparse.ArgumentParser(description="fund-track 资金追踪更新入口（4 个子模块：3 个数据模块 + 首页）")
    ap.add_argument("target", nargs="?", default="", help="口令：更新资金追踪 / 更新股指期货 / 更新ETF资金 / 更新基差")
    ap.add_argument("--list", action="store_true", help="列出保留模块与命令词")
    ap.add_argument("--check", action="store_true", help="只巡检（不取数），并校验汇总页顺序")
    ap.add_argument("--dry-run", action="store_true", help="只打印将执行的命令，不实际取数")
    ap.add_argument("--verify", action="store_true", help="追加 index-futures 原始数据独立校验")
    args = ap.parse_args()

    if args.list:
        print("资金追踪（3 个数据子模块 + 1 个综合首页，共 4 个 Tab）—— 总口令：「更新资金追踪」按以下顺序更新（首页最后生成）：")
        print_table(list(MODULES))
        print("\n用法：python update.py 更新资金追踪   （单模块：python update.py 更新资金首页 / 更新股指期货 / 更新ETF资金 / 更新基差）")
        return 0

    keys = resolve(args.target) if args.target else list(MODULES)
    if args.check:
        print(f"巡检（不取数）：{len(keys)} 个子模块")
        print_table(keys)
        got, want, same = summary_order()
        print(("✅" if same else "⚠️") + f" 汇总页 Tab 顺序：页面 {got} ｜ 注册表 {want}")
        try:
            import build_page
            summary_ok = build_page.check()
        except Exception as e:
            print(f"⚠️ 汇总页集成检查失败：{e}")
            summary_ok = False
        return 0 if (same and summary_ok and all(module_status(k)[2].exists() for k in keys)) else 1

    ok = True
    for k in keys:
        ok = run_steps(k, dry=args.dry_run, verify=args.verify) and ok
    if args.dry_run:
        print("\n（--dry-run：未实际取数或写盘）")
    elif ok:
        changed = sync_summary()
        if changed:
            print(f"🔄 汇总页副标题日期已同步：{' / '.join(changed)}")
        # 重新装配单页集成版 index.html（3 个子 Tab 直接集成，不再使用 iframe）
        try:
            import build_page
            build_page.build()
            import build_page as _bp
            print(f"✅ 已重建资金追踪集成页：{len(_bp.MODULE_META)} 个子 Tab 直接集成（无 iframe，首页首位默认展示）")
        except Exception as e:
            ok = False
            print(f"⚠️ 汇总页集成重建失败：{e}")
        got, want, same = summary_order()
        if not same:
            print(f"⚠️ 汇总页 Tab 顺序与注册表不一致：{got} vs {want}")
    print(f"\n{'✅ 全部完成' if ok else '⚠️ 有失败项'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

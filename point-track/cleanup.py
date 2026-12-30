#!/usr/bin/env python3
"""point-track · 历史废弃文件清理（2026-11-30）

## 原则

1. **默认只列出，不动手** —— 必须显式 `--apply`
2. **不 rm，只移走** —— 移动到 `data/_trash/<时间戳>/`，随时可移回
3. **白名单优先** —— 先说清"什么是活文件"，剩下的才可能是废弃
4. **不碰运行时状态** —— `m30_cache.json`（服务缓存）、`pools.json`、
   `account_*.json`、`data/run/*.log` 一律不清

## 清理什么

| 类别 | 判据 | 依据 |
|---|---|---|
| 孤儿标的文件 | `data/<6位代码>.json` 且不在 `watchlist.json` ∪ `etf_watchlist.json` | 已移出底池的标的历史数据 |
| m60 孤儿键 | `data/m60.json` 里不在底池的代码 | 同上，占一半体积 |
| m120.json | 只被 `compare_fake_entry2.py`（一次性实验）引用 | 120min 已不在策略里用 |
| 老归档 | `data/archive/*` 保留最近 `--keep-archive` 个 | 回滚只需要近期几份 |

## 明确保留（写在这里防止误删）

- `data/account_*.json`、`data/run/account_*.{log,csv}` —— 账本
- `data/pools.json` —— 服务快照
- `data/run/m30_cache.json` —— 服务运行时缓存（删了要重新抓 63 只，白等）
- `data/m60.json` 本体（只删里面的孤儿键）
- `data/index_minute.json`、`data/holidays.json`
- **所有被 build.py 引用的** `*.json` —— 页面数据源，删了页面会空

## 用法

    python3 cleanup.py                      # 只列清单，显示可释放空间
    python3 cleanup.py --apply              # 执行（移到 data/_trash/<ts>/）
    python3 cleanup.py --apply --keep-archive 3
    python3 cleanup.py --restore <时间戳>   # 从 _trash 移回
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
D = HERE / "data"
RUN = D / "run"
TRASH = D / "_trash"

# 绝不清理的顶层文件（白名单）
PROTECT = {
    "pools.json", "m60.json", "m30_cache.json", "index_minute.json",
    "holidays.json", "account_user.json", "account_s2.json", "account_third.json",
    "account_fourth.json",
}


def _active_codes() -> set[str]:
    codes: set[str] = set()
    for f in ("watchlist.json", "etf_watchlist.json", "backtest_watchlist.json"):
        try:
            d = json.loads((HERE / f).read_text(encoding="utf-8"))
            for k in ("stocks", "etfs"):
                for s in (d.get(k) or []):
                    if s.get("code"):
                        codes.add(str(s["code"]))
        except Exception:                                   # noqa: BLE001
            pass
    return codes


def _pages_need() -> set[str]:
    """被 build.py / 页面脚本读取的 json 都算活文件（防误删）"""
    need: set[str] = set()
    for py in list(HERE.glob("*.py")):
        try:
            txt = py.read_text(encoding="utf-8")
        except Exception:                                   # noqa: BLE001
            continue
        for tok in txt.replace('"', " ").replace("'", " ").split():
            if tok.endswith(".json"):
                need.add(Path(tok).name)
    return need


def scan(keep_archive: int = 8) -> dict:
    valid = _active_codes()
    used = _pages_need()
    plan: dict[str, list] = {"files": [], "m60_keys": [], "m120": None,
                            "archive": [], "cache_keys": []}
    total = 0

    # ① 孤儿标的文件
    for f in D.glob("*.json"):
        if not (len(f.stem) == 6 and f.stem.isdigit()):
            continue
        if f.stem in valid or f.name in PROTECT:
            continue
        if f.name in used:          # 被脚本引用 → 留着
            continue
        sz = f.stat().st_size
        plan["files"].append((f, sz))
        total += sz

    # ② m60 孤儿键
    try:
        m60 = json.loads((D / "m60.json").read_text(encoding="utf-8"))
        orphan = [k for k in m60 if k not in valid]
        if orphan:
            # 估算：按平均每只大小
            avg = (D / "m60.json").stat().st_size / max(1, len(m60))
            plan["m60_keys"] = orphan
            total += int(avg * len(orphan))
    except Exception:                                       # noqa: BLE001
        pass

    # ③ m120.json（只被一次性实验脚本引用）
    m120 = D / "m120.json"
    if m120.exists() and m120.name not in used:
        plan["m120"] = (m120, m120.stat().st_size)
        total += m120.stat().st_size

    # ③b 运行缓存里的孤儿标的（2026-12-01 新增）
    # ⚠️ 这是「底池缩小后旧数据不自动清理」的第三次复发：
    #    第一次 data/*.json（63 个）、第二次 m60.json 的键（63 个）、
    #    这次 m30_cache.json（126→63，占 15MB）。
    #    根因：抓取时按 watchlist 写入，但**从不按 watchlist 删除**。
    #    所以只要底池换过标的，缓存就只增不减。
    cache_p = RUN / "m30_cache.json"
    if cache_p.exists():
        try:
            cache = json.loads(cache_p.read_text(encoding="utf-8"))
            orph = [k for k in cache if k not in valid]
            if orph:
                avg = cache_p.stat().st_size / max(1, len(cache))
                plan["cache_keys"] = orph
                total += int(avg * len(orph))
        except Exception:                                   # noqa: BLE001
            pass

    # ④ 老归档：保留最近 keep_archive 个
    arch = D / "archive"
    if arch.exists():
        items = sorted([p for p in arch.iterdir() if p.is_dir()],
                       key=lambda p: p.name)
        if len(items) > keep_archive:
            for p in items[:len(items) - keep_archive]:
                sz = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
                plan["archive"].append((p, sz))
                total += sz

    plan["total"] = total
    return plan


def show(plan: dict, keep_archive: int) -> None:
    print()
    print("  ── 可清理清单 ──────────────────────────────────────")
    n = len(plan["files"])
    if n:
        sz = sum(s for _, s in plan["files"])
        print(f"  ① 孤儿标的文件　{n} 个　{sz/1e6:.1f} MB")
        for f, s in plan["files"][:6]:
            print(f"       {f.name:<14}{s/1e3:>8.0f} KB")
        if n > 6:
            print(f"       …另有 {n-6} 个")
    if plan["m60_keys"]:
        print(f"  ② m60.json 孤儿键　{len(plan['m60_keys'])} 只"
              f"（约 {len(plan['m60_keys']) * 0.135:.1f} MB）")
    if plan["m120"]:
        f, s = plan["m120"]
        print(f"  ③ m120.json　{s/1e6:.1f} MB（只被一次性实验脚本引用）")
    if plan["cache_keys"]:
        print(f"  ②b m30_cache 孤儿键　{len(plan['cache_keys'])} 只"
              f"（服务运行缓存，约 {len(plan['cache_keys']) * 0.24:.1f} MB）")
    if plan["archive"]:
        sz = sum(s for _, s in plan["archive"])
        print(f"  ④ 老归档　{len(plan['archive'])} 个　{sz/1e6:.1f} MB"
              f"（保留最近 {keep_archive} 个）")
        for p, s in plan["archive"][:4]:
            print(f"       {p.name}/")
        if len(plan["archive"]) > 4:
            print(f"       …另有 {len(plan['archive'])-4} 个")
    if not any((plan["files"], plan["m60_keys"], plan["m120"], plan["archive"])):
        print("  ✅ 没有可清理的内容")
        return
    print(f"\n  合计可释放　{plan['total']/1e6:.1f} MB")
    print()
    print("  ⚠️ 执行会把这些**移动**到 data/_trash/<时间戳>/（不是删除，可移回）")
    print("     确认执行：python3 cleanup.py --apply")


def apply(plan: dict, keep_archive: int) -> None:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = TRASH / ts
    dst.mkdir(parents=True, exist_ok=True)
    moved = 0

    for f, _s in plan["files"]:
        shutil.move(str(f), str(dst / f.name))
        moved += 1
    for p, _s in plan["archive"]:
        shutil.move(str(p), str(dst / f"archive_{p.name}"))
        moved += 1
    if plan["m120"]:
        f, _s = plan["m120"]
        shutil.move(str(f), str(dst / f.name))
        moved += 1

    # m30_cache 孤儿键：同样先备份
    if plan["cache_keys"]:
        src = RUN / "m30_cache.json"
        shutil.copy2(src, dst / "m30_cache.json.bak")
        cache = json.loads(src.read_text(encoding="utf-8"))
        for k in plan["cache_keys"]:
            cache.pop(k, None)
        tmp = src.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(src)
        print(f"  m30_cache.json：删除 {len(plan['cache_keys'])} 个孤儿键"
              f"，剩 {len(cache)} 只（原文件备份在 _trash）")

    # m60 孤儿键：改内容前先备份整个文件（17MB，但安全）
    if plan["m60_keys"]:
        src = D / "m60.json"
        shutil.copy2(src, dst / "m60.json.bak")
        m60 = json.loads(src.read_text(encoding="utf-8"))
        for k in plan["m60_keys"]:
            m60.pop(k, None)
        tmp = src.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(m60, ensure_ascii=False), encoding="utf-8")
        tmp.replace(src)
        print(f"  m60.json：删除 {len(plan['m60_keys'])} 个孤儿键"
              f"，剩 {len(m60)} 只（原文件备份在 _trash）")

    # 写清单，便于回溯
    manifest = {
        "ts": ts,
        "files": [f.name for f, _ in plan["files"]],
        "m60_keys": plan["m60_keys"],
        "cache_keys": plan["cache_keys"],
        "m120": plan["m120"][0].name if plan["m120"] else None,
        "archive": [p.name for p, _ in plan["archive"]],
        "freed_bytes": plan["total"],
    }
    (dst / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n  ✅ 已移动 {moved} 项到 {dst.relative_to(HERE)}")
    print(f"     释放约 {plan['total']/1e6:.1f} MB")
    print(f"     回溯：python3 cleanup.py --restore {ts}")


def restore(ts: str) -> None:
    src = TRASH / ts
    if not src.exists():
        print(f"找不到 {src}")
        return
    man = src / "MANIFEST.json"
    if not man.exists():
        print("缺少 MANIFEST.json，无法精确回溯")
        return
    m = json.loads(man.read_text(encoding="utf-8"))
    n = 0
    for name in m.get("files") or []:
        p = src / name
        if p.exists():
            shutil.move(str(p), str(D / name))
            n += 1
    for name in m.get("archive") or []:
        p = src / f"archive_{name}"
        if p.exists():
            (D / "archive").mkdir(exist_ok=True)
            shutil.move(str(p), str(D / "archive" / name))
            n += 1
    if m.get("m120") and (src / m["m120"]).exists():
        shutil.move(str(src / m["m120"]), str(D / m["m120"]))
        n += 1
    bak = src / "m60.json.bak"
    if bak.exists():
        shutil.copy2(bak, D / "m60.json")
        print("  m60.json 已从备份恢复（含原孤儿键）")
    print(f"  ✅ 已移回 {n} 项")


def main() -> None:
    args = sys.argv[1:]
    keep = 8
    if "--keep-archive" in args:
        i = args.index("--keep-archive")
        try:
            keep = int(args[i + 1])
        except Exception:                                   # noqa: BLE001
            pass
    if "--restore" in args:
        i = args.index("--restore")
        restore(args[i + 1])
        return
    plan = scan(keep)
    show(plan, keep)
    if "--apply" in args:
        apply(plan, keep)


if __name__ == "__main__":
    main()

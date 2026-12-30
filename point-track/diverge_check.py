#!/usr/bin/env python3
"""point-track · 账本分叉检测（2026-11-30）

## 解决什么问题

`recover.sh` 恢复服务后，最大的疑问是：**「断线那段时间，账本还对不对？」**

如果断线期间漏了交易，实盘账本就会和"同口径重放"产生分叉。
但**绝不能自动重建** —— 重建是破坏性操作（归档旧账、清空流水），
判断错一次就把正确的记录冲掉了。

所以本脚本**只读对比**，把差异摆出来让人决定。

## 怎么做到只读

`rebuild_accounts.py` 新增了 `--dry-run`：
跑完整重放逻辑，但跳过归档 / 清流水 / 保存账本，最后把结果以
`__DRYRUN_JSON__{...}` 打在 stdout。
本脚本解析那行 JSON，与磁盘账本比较 —— 全程不写任何文件。

（2026-11-30 第一版曾用"备份账本 → 跑真 rebuild → 还原"，
 这是错的：万一中途异常，账本就被覆盖了。dry-run 才是正解。）

## 比什么、容忍多少

| 维度 | 判据 |
|---|---|
| 持仓只数 | 必须完全相同 |
| 买/卖笔数 | 必须完全相同 |
| 总资产 | 相对差 < 0.5% |
| 持仓标的集合 | 必须完全相同（列出差的） |

## ⚠️ 盘中会出现"假分叉"

服务按**实时价**成交，重放按**bar 收盘价**成交 —— 同一笔交易价差可达 1%。
所以盘中（尤其盘中刚成交）看到 0.5%~2% 的资产差是**正常的**。
真正该信的是**收盘后**跑一次。

## 输出约定
- 无分叉 → 打印 ✅，退出码 0
- 有分叉 → 打印差异明细 + 建议，退出码 1（`recover.sh` 会照常继续，只是提示）
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
D = HERE / "data"

TOL = 0.005          # 总资产相对容忍度


def _real(k: str) -> dict:
    try:
        return json.loads((D / f"account_{k}.json").read_text(encoding="utf-8"))
    except Exception:                                       # noqa: BLE001
        return {}


def _summ(a: dict) -> dict:
    pos = a.get("positions") or {}
    mv = sum((x.get("last") or x.get("cost") or 0) * x.get("qty", 0)
             for x in pos.values())
    cash = a.get("cash") or 0
    tr = a.get("trades") or []
    return {"n_pos": len(pos), "total": cash + mv,
            "buys": sum(1 for t in tr if t.get("side") == "buy"),
            "sells": sum(1 for t in tr if t.get("side") == "sell"),
            "codes": {p.get("code"): p.get("name") for p in pos.values()}}


def dry_run() -> dict | None:
    """调 rebuild 的只读重放 → 每账户摘要"""
    try:
        r = subprocess.run(
            [sys.executable, str(HERE / "rebuild_accounts.py"),
             "--from-cache", "--dry-run", "--json"],
            cwd=str(HERE), capture_output=True, text=True, timeout=1800)
    except Exception as e:                                  # noqa: BLE001
        print(f"   ⚠️ 重放超时/失败：{type(e).__name__}: {e}")
        return None
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        print(f"   ⚠️ 重放失败（rc={r.returncode}）：{tail[-1][:140] if tail else '无输出'}")
        return None
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("__DRYRUN_JSON__"):
            try:
                return json.loads(ln[len("__DRYRUN_JSON__"):])
            except Exception:                               # noqa: BLE001
                return None
    print("   ⚠️ 重放未输出结果（结构不符，可能是 rebuild 版本变化）")
    return None


LABELS = {"user": "策略1", "s2": "策略2", "third": "策略3"}


def main() -> None:
    if not (D / "account_user.json").exists():
        print("   ⚠️ 找不到账户文件，跳过分叉检测")
        return

    replay = dry_run()
    if not replay:
        return

    diffs: list[tuple[str, list[str], list[str]]] = []   # 真分叉
    softs: list[tuple[str, list[str]]] = []              # 仅资产差异
    for k, label in LABELS.items():
        A, B = replay.get(k) or {}, _summ(_real(k))
        if not A or not B:
            continue
        # ===== 判据分级（2026-11-30 改进）=====
        # 「结构差异」才是真分叉：持仓只数 / 买笔数 / 卖笔数 / 持仓标的集合。
        # 「资产差异」在盘中**必然存在** —— 服务按实时价成交、重放按 bar 收盘价，
        # 加上持仓市值用的计价时点不同，2~3% 是常态。
        # 第一版把资产差异也当分叉，结果每次盘中跑都报警，等于把真信号淹掉。
        hard: list[str] = []      # 结构差异 → 真分叉
        soft: list[str] = []      # 仅资产差异 → 参考

        if A["n_pos"] != B["n_pos"]:
            hard.append(f"持仓 {B['n_pos']}→{A['n_pos']}")
        if A["buys"] != B["buys"] or A["sells"] != B["sells"]:
            hard.append(f"成交 买{B['buys']}→{A['buys']} 卖{B['sells']}→{A['sells']}")
        only_b = set(B["codes"]) - set(A["codes"])
        only_a = set(A["codes"]) - set(B["codes"])
        if only_b:
            hard.append("实盘多持 " + ",".join(list(B["codes"][c] for c in only_b)[:3]))
        if only_a:
            hard.append("实盘少持 " + ",".join(list(A["codes"][c] for c in only_a)[:3]))

        if B["total"] and abs(A["total"] / B["total"] - 1) > TOL:
            soft.append(f"资产 {B['total']/1e4:.1f}万→{A['total']/1e4:.1f}万"
                        f"（{(A['total']/B['total']-1)*100:+.2f}%）")

        if hard:
            diffs.append((label, hard, soft))
        elif soft:
            softs.append((label, soft))

    if not diffs:
        print("   ✅ 结构一致：持仓、成交笔数、持仓标的集合全部相同")
        if softs:
            for label, sl in softs:
                print(f"      参考：[{label}] " + "；".join(sl)
                      + "　← 盘中计价口径差异，不算分叉")
        return

    print("   ❌ 检测到结构分叉（持仓/笔数/标的不一致 → 账本偏离规则）：")
    for label, hard, soft in diffs:
        print(f"      [{label}] " + "；".join(hard))
        if soft:
            print(f"              辅助：{'；'.join(soft)}")
    print()
    print("      处理：先确认是否断线期间漏了交易；确认后才重建")
    print("            ./recover.sh --rebuild")
    sys.exit(1)


if __name__ == "__main__":
    main()

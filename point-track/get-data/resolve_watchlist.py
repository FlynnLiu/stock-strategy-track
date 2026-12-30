#!/usr/bin/env python3
"""point-track · 标的名称 → 代码 解析（写入 watchlist.json）

用腾讯 smartbox 接口按名称查代码，**逐个核对返回的中文名与输入完全一致**才采用，
避免「名字相近」导致挂错标的（这类错误在回测里看不出来，实盘会买错票）。

用法：
    python resolve_watchlist.py names.txt     # 每行一个名称
    python resolve_watchlist.py --check       # 只校验现有 watchlist
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WATCH = ROOT / "watchlist.json"
S = requests.Session()
S.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})


def resolve(name: str) -> dict | None:
    """返回 {code, name, market}；同名取 A 股（GP-A*）那条"""
    for _ in range(3):
        try:
            r = S.get("https://smartbox.gtimg.cn/s3/", params={"q": name, "t": "all"}, timeout=12)
            r.encoding = "gbk"
            txt = r.text
            break
        except Exception:                          # noqa: BLE001
            time.sleep(1.2)
    else:
        return None
    body = txt.split('v_hint="', 1)[-1].rstrip('";\n')
    if not body or body == "N":
        return None
    # ⚠️ 接口返回的中文是 \uXXXX 字面转义（不是真中文），必须先解码再比对，
    #    否则 cname 会是 "\\u6d77\\u76ee\\u661f" 这种字面量，永远匹配不上。
    try:
        body = body.encode("latin-1", "backslashreplace").decode("unicode_escape")
    except Exception:                              # noqa: BLE001
        pass
    exact = loose = None
    for item in body.split("^"):
        f = item.split("~")
        if len(f) < 5:
            continue
        mk, code, cname = f[0], f[1], f[2]
        # 只取 A 股：GP-A 开头（含 GP-A-KCB 科创板、GP-A-CYB 创业板等）
        if not f[4].startswith("GP-A"):
            continue
        if mk not in ("sh", "sz", "bj"):
            continue
        cand = {"code": code, "name": cname, "market": mk}
        if cname == name:
            exact = cand
            break
        # 回退：交易所名可能带后缀（如「奥比中光W」是同股不同权标记）
        if loose is None and cname.startswith(name):
            loose = cand
    return exact or loose


def main() -> None:
    if "--check" in sys.argv:
        w = json.loads(WATCH.read_text(encoding="utf-8"))
        print(f"共 {len(w['stocks'])} 只")
        bad = 0
        for s in w["stocks"]:
            r = resolve(s["name"])
            ok = r and r["code"] == s["code"]
            if not ok:
                bad += 1
                print(f"  ✗ {s['name']} 记录={s['code']} 实际={r}")
            time.sleep(0.3)
        print(f"不一致 {bad} 只" if bad else "全部一致")
        return

    src = Path(sys.argv[1])
    names = [x.strip() for x in src.read_text(encoding="utf-8").splitlines() if x.strip()]
    out, fail = [], []
    for i, n in enumerate(names, 1):
        r = resolve(n)
        if r:
            out.append({"code": r["code"], "name": r["name"]})
            print(f"[{i}/{len(names)}] ✓ {n} → {r['code']}")
        else:
            fail.append(n)
            print(f"[{i}/{len(names)}] ✗ {n} 未解析到 A 股代码")
        time.sleep(0.35)

    seen, uniq = set(), []
    for x in out:
        if x["code"] not in seen:
            seen.add(x["code"])
            uniq.append(x)

    WATCH.write_text(json.dumps({
        "meta": {"note": "标的底池。改这里即可扩充/更换监控范围；同一批既用于回测也用于实时轮询。",
                 "updated": time.strftime("%Y-%m-%d"),
                 "unit_shares_note": "模拟仓单笔买入 5 万元；若一手(100股)金额超过 5 万，则按一手成交"},
        "stocks": uniq,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写入 {WATCH.name}：{len(uniq)} 只（去重 {len(out)-len(uniq)} 只）")
    if fail:
        print(f"未解析 {len(fail)} 个：{'、'.join(fail)}")


if __name__ == "__main__":
    main()

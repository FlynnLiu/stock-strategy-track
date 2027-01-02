#!/usr/bin/env python3
"""把 fund-track 的各子页面直接集成进汇总页 index.html（不再使用 iframe，首页 Tab 默认首位展示）。

背景
----
子模块 gen_html.py 仍各自生成完整的 ``<模块>/index.html``（便于单独打开与调试）；
本脚本在每次更新后，把三个子页面的样式、正文与脚本抽取出来，装配成一个
**单页集成** 的 ``fund-track/index.html``：

* 每个子模块挂载在独立的 Shadow DOM 中，CSS 完全隔离（避免三个页面的同名类互相覆盖）；
* 子页面脚本用「作用域 document」包裹执行，`document.getElementById` 只查询本模块的 Shadow DOM；
* Chart.js 只加载一次，三个模块的图表都在同一张页面内渲染；
* 不产生任何 iframe。

用法
----
    python build_page.py          # 重建 index.html
    python build_page.py --check  # 只校验 index.html 是否为集成版且不落后于子页面
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 子模块元数据（顺序 = Tab 顺序；sub 中的日期由各模块数据文件实时读取）
MODULE_META = [
    {
        "id": "home", "tier": "daily", "name": "首页", "cmd": "更新资金首页",
        "src": "home/index.html",
        "sub": "🟢 天级别 · 衍生品资金/机构方向综合解读（看涨还是看跌 · 加仓还是减仓 · 看涨/看跌品种）· 数据截至 {date}",
        "data": "home/analysis.json",
    },
    {
        "id": "sim-portfolio", "tier": "daily", "name": "模拟仓", "cmd": "更新模拟仓",
        "src": "sim-portfolio/index.html",
        "sub": "🟢 天级别 · 7 大指数分开记录每日解读与预判 · 模拟仓位/净值与事后命中复盘（历史预判固化不改）· 数据截至 {date}",
        "data": "sim-portfolio/summary.json",
    },
    {
        "id": "index-futures", "tier": "daily", "name": "股指期货", "cmd": "更新股指期货",
        "src": "index-futures/index.html",
        "sub": "🟢 天级别 · 中信期货净空单 · 多周期解读(短/中/长/超长) · 品种/合约结构 · 四大标的指数走势 · 评级 A/B · 数据截至 {date}",
        "data": "index-futures/futures_all.json",
    },
    {
        "id": "etf-flow", "tier": "daily", "name": "被动 / 国家队", "cmd": "更新ETF资金",
        "src": "etf-flow/index.html",
        "sub": "🟢 天级别 · 宽基 ETF 份额申赎（国家队足迹）· 规模变化 ≠ 资金流入 · 数据截至 {date}（T+1）",
        "data": "etf-flow/snapshot.json",
    },
    {
        "id": "basis", "tier": "daily", "name": "对冲 / 量化", "cmd": "更新基差",
        "src": "basis/index.html",
        "sub": "🟢 天级别 · 股指期货基差 & 年化贴水 + 期权 PCR（对冲盘 / 拥挤度）· 多周期解读 + 沪深300 对照 · 数据截至 {date}",
        "data": "basis/history.json",
    },
]

CHART_CDN = "https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"


def latest_date(rel_data: str) -> str:
    """读取子模块数据文件最新日期（daily[-1].date）。"""
    p = ROOT / rel_data
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        daily = data.get("daily") if isinstance(data, dict) else data
        if isinstance(daily, list) and daily:
            d = daily[-1]
            if isinstance(d, dict) and d.get("date"):
                return str(d["date"])[:10]
    except Exception:
        pass
    return ""


def js_str(s: str) -> str:
    """单引号 JS 字符串字面量。"""
    return "'" + str(s).replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ") + "'"


def modules_js() -> str:
    lines = ["var MODULES = ["]
    for m in MODULE_META:
        sub = m["sub"].format(date=latest_date(m["data"]) or "—")
        lines.append(
            "  { id: %s, tier: '%s',  name: %s, cmd: %s, src: %s, sub: %s },"
            % (js_str(m["id"]), m["tier"], js_str(m["name"]), js_str(m["cmd"]), js_str(m["src"]), js_str(sub))
        )
    lines.append("];")
    return "\n".join(lines)


def extract_module(rel_html: str):
    """从子页面 index.html 抽取 (scoped_css, body_html, inline_js)。"""
    src = (ROOT / rel_html).read_text(encoding="utf-8")

    m_style = re.search(r"<style[^>]*>(.*?)</style>", src, re.S)
    css = m_style.group(1) if m_style else ""
    # CSS 隔离到 Shadow DOM：:root 变量挂宿主 :host；原 body 样式映射到 shadow 内部包裹层 .mod-body。
    # ⚠️ 不能把 body 的 padding 放 :host：外层汇总页有 `* { margin:0; padding:0 }`，按 CSS 规范外部规则优先级
    #    高于 shadow 内 :host，会把 :host 的 padding 抹成 0，导致子页标题紧贴上方 Tab 栏（间隔失效）。
    css = re.sub(r":root\b", ":host", css)
    css = re.sub(r"(?<![\w.#-])body(?=\s*[,{])", ".mod-body", css)
    css = ":host { display: block; box-sizing: border-box; background: var(--bg, #f6f8fb); }\n.mod-body { min-height: 100%; box-sizing: border-box; }\n" + css

    m_body = re.search(r"<body[^>]*>(.*?)</body>", src, re.S)
    body = m_body.group(1) if m_body else ""

    scripts = []
    for mo in re.finditer(r"<script([^>]*)>(.*?)</script>", body, re.S):
        attrs, code = mo.group(1), mo.group(2)
        if re.search(r"\bsrc\s*=", attrs):
            continue  # Chart.js 统一在汇总页加载一次
        if code.strip():
            scripts.append(code.strip())

    body = re.sub(r"<script\b[^>]*>.*?</script>\s*", "", body, flags=re.S)
    # 内联 onclick 改为事件委托（Shadow DOM 内联 handler 找不到被 IIFE 包裹的函数）
    body = re.sub(r'\sonclick="toggleMonth\(this\)"', ' data-toggle-month="1"', body)
    body = re.sub(r"\sonclick='toggleMonth\(this\)'", ' data-toggle-month="1"', body)
    body = '<div class="mod-body">\n' + body + '\n</div>'

    inline_js = "\n;\n".join(scripts)
    inline_js = inline_js.replace("</script", "<\\/script")
    return css.strip(), body.strip(), inline_js


SHELL_HEAD = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>fund-track · 资金追踪</title>
<style>
  :root { --bg: #f6f8fb; --card-bg: #ffffff; --card-border: #e3e8ef; --text: #1f2937; --text-secondary: #5b6b7f; --accent: #b87514; }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif; background: var(--bg); color: var(--text); height: 100vh; display: flex; flex-direction: column; overflow: hidden; }

  .header { padding: 10px 20px 0; background: var(--card-bg); border-bottom: 1px solid var(--card-border); flex-shrink: 0; }
  .header h1 { font-size: 17px; text-align: center; }
  .header .sub { font-size: 11px; color: var(--text-secondary); margin-top: 2px; text-align: center; }

  .tabs { display: flex; gap: 4px; margin-top: 10px; overflow-x: auto; }
  .tab { padding: 7px 14px; font-size: 12.5px; color: var(--text-secondary); cursor: pointer; border-bottom: 2px solid transparent; white-space: nowrap; background: none; border-top: none; border-left: none; border-right: none; font-family: inherit; }
  .tab:hover { color: var(--text); }
  .tab.active { color: var(--accent); border-bottom-color: var(--accent); font-weight: 600; }
  .tab .tf { display: inline-block; margin-left: 5px; padding: 0 4px; vertical-align: 1px; font-size: 9.5px; line-height: 14px; font-weight: 500; border: 1px solid currentColor; border-radius: 3px; }
  .tab .tf.d { color: #12864a; }

  /* 三个子模块直接挂载在各自 Shadow DOM 中；当前激活的模块占满剩余高度并独立滚动 */
  .content { flex: 1; min-height: 0; overflow: hidden; position: relative; }
  .module { display: none; width: 100%; height: 100%; overflow-y: auto; overflow-x: hidden; }
  .module.active { display: block; }
</style>
</head>
<body>
<div class="header">
  <h1>fund-track · 资金追踪</h1>
  <div class="sub" id="subline"></div>
  <div class="tabs" id="tabs"></div>
</div>

<div class="content" id="content">
"""


def build_shell(modules: list) -> str:
    """生成完整 index.html（含模板、挂载脚本与各模块脚本）。"""
    out = [SHELL_HEAD]
    # 模块宿主占位
    for i, m in enumerate(modules):
        out.append(
            '  <div class="module%s" id="mod-%s" data-mod="%s"></div>\n'
            % (" active" if i == 0 else "", m["id"], m["id"])
        )
    out.append("</div>\n\n")

    # 三个模块的模板（Shadow DOM 源）
    for m in modules:
        out.append('<template id="tpl-%s">\n' % m["id"])
        out.append("<style>\n" + m["css"] + "\n</style>\n")
        out.append(m["body"] + "\n")
        out.append("</template>\n")
    out.append("\n")

    out.append('<script src="%s"></script>\n\n' % CHART_CDN)

    # 汇总页壳脚本：Tab 切换 + Shadow DOM 挂载 + 作用域 document
    out.append("<script>\n" + modules_js() + "\n")
    out.append(r"""
(function () {
  var TIER = { daily: { text: '日更', cls: 'd', tip: '天级别：每个交易日收盘后更新；口令「更新资金追踪」一次更新全部 ' + MODULES.length + ' 个子模块' } };
  function tierOf(m) { return TIER[m.tier] || TIER.daily; }

  var tabsEl = document.getElementById('tabs');
  var contentEl = document.getElementById('content');
  var scopeDocs = {};
  window.__FUND_SCOPE_DOCS = scopeDocs;

  function makeScopeDocument(root, host) {
    return new Proxy(document, {
      get: function (target, prop) {
        if (prop === 'getElementById') return function (id) { return root.getElementById(id); };
        if (prop === 'querySelector') return function (sel) { return root.querySelector(sel); };
        if (prop === 'querySelectorAll') return function (sel) { return root.querySelectorAll(sel); };
        if (prop === 'documentElement') return host;
        if (prop === 'body') return root.querySelector('.container') || host;
        var v = target[prop];
        return (typeof v === 'function') ? v.bind(target) : v;
      }
    });
  }

  MODULES.forEach(function (m, i) {
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tab' + (i === 0 ? ' active' : '');
    btn.dataset.tab = m.id;
    btn.appendChild(document.createTextNode(m.name));
    var tf = tierOf(m);
    var badge = document.createElement('span');
    badge.className = 'tf ' + tf.cls;
    badge.textContent = tf.text;
    badge.title = tf.tip;
    btn.appendChild(badge);
    btn.addEventListener('click', function () { switchTab(i); });
    tabsEl.appendChild(btn);

    var host = document.getElementById('mod-' + m.id);
    var tpl = document.getElementById('tpl-' + m.id);
    var root = host.attachShadow({ mode: 'open' });
    root.appendChild(tpl.content.cloneNode(true));

    // 月份折叠按钮（index-futures 的 data-toggle-month）+ 其他可能的委托点击
    root.addEventListener('click', function (e) {
      var el = e.target && e.target.closest ? e.target.closest('[data-toggle-month]') : null;
      if (!el) return;
      var body = el.nextElementSibling;
      var icon = el.querySelector('.toggle-icon');
      if (!body) return;
      if (body.style.display === 'none') {
        body.style.display = '';
        if (icon) icon.textContent = '▾';
      } else {
        body.style.display = 'none';
        if (icon) icon.textContent = '▸';
      }
    });

    scopeDocs[m.id] = makeScopeDocument(root, host);
  });

  function sublineOf(m) {
    return m.sub + '　｜　总口令：更新资金追踪（更新全部 ' + MODULES.length + ' 个 Tab）　·　单独更新本模块：' + m.cmd;
  }

  function switchTab(i, writeHash) {
    var tabs = tabsEl.querySelectorAll('.tab');
    tabs.forEach(function (el, j) { el.classList.toggle('active', j === i); });
    MODULES.forEach(function (m, j) {
      var host = document.getElementById('mod-' + m.id);
      if (host) host.classList.toggle('active', j === i);
    });
    document.getElementById('subline').textContent = sublineOf(MODULES[i]);
    if (writeHash) {
      try { history.replaceState(null, '', '#' + MODULES[i].id); } catch (e) {}
    }
    // 让隐藏时初始化的 Chart.js 在显示后重新测量画布尺寸
    requestAnimationFrame(function () { window.dispatchEvent(new Event('resize')); });
  }

  // 支持 #etf-flow / #basis 之类的地址直接定位子 Tab
  var initial = 0;
  var hash = String((location.hash || '').replace(/^#/, '') || (new URLSearchParams(location.search).get('tab') || ''));
  if (hash) {
    for (var k = 0; k < MODULES.length; k++) {
      if (MODULES[k].id === hash) { initial = k; break; }
    }
  }
  switchTab(initial, false);
  window.__fundSwitchTab = switchTab;
})();
</script>
""")

    # 各模块脚本：用作用域 document 包裹，变量互不污染全局
    for m in modules:
        if not m["js"]:
            continue
        out.append('<script data-module="%s">\n' % m["id"])
        out.append("(function (document, window) {\n")
        out.append(m["js"] + "\n")
        out.append("})(window.__FUND_SCOPE_DOCS[%s], window);\n" % js_str(m["id"]))
        out.append("</script>\n")

    out.append("</body>\n</html>\n")
    return "".join(out)


def build() -> str:
    modules = []
    for meta in MODULE_META:
        css, body, js = extract_module(meta["src"])
        modules.append({**meta, "css": css, "body": body, "js": js})
    html = build_shell(modules)
    (ROOT / "index.html").write_text(html, encoding="utf-8")
    return html


def check() -> bool:
    p = ROOT / "index.html"
    if not p.exists():
        print("❌ 缺少 index.html")
        return False
    src = p.read_text(encoding="utf-8")
    has_iframe = "<iframe" in src.lower()
    has_modules = all(('id="mod-%s"' % m["id"]) in src for m in MODULE_META)
    # 汇总页必须不早于任一子页面（否则说明子页面已更新但汇总页未重建）
    stale = []
    if p.exists():
        mt = p.stat().st_mtime
        for m in MODULE_META:
            sp = ROOT / m["src"]
            if sp.exists() and sp.stat().st_mtime > mt + 1:
                stale.append(m["id"])
    ok = (not has_iframe) and has_modules and not stale
    print(("✅" if ok else "⚠️") + " 资金追踪汇总页：%s｜子模块全部直接集成：%s｜iframe：%s%s" % (
        "直接集成" if (not has_iframe and has_modules) else "未集成",
        "是" if has_modules else "否",
        "无" if not has_iframe else "存在",
        ("｜滞后于子页面：" + " / ".join(stale)) if stale else "",
    ))
    return ok


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(0 if check() else 1)
    html = build()
    print(f"✅ 已生成集成版 {ROOT / 'index.html'}（{len(html):,} bytes，{len(MODULE_META)} 个子模块直接集成，无 iframe）")
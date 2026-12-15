"""实测卡片对齐、长短页切换时的水平位置与卡片入场动效。

背景：`.card+.card{margin-top:14px}`（纵向堆叠间距）漏进网格布局时，
同排第二张卡会多吃 14px 上边距 → 顶边错位、高度也差 14px，看起来「不等高」。
本脚本把这个契约钉死，防止回归。

用法：
  python tests\\ui_card_layout_check.py
  set CARD_TEST_PAGE=file:///...  && python tests\\ui_card_layout_check.py   # 验证旧页面确实会失败

判定：遍历所有 grid 容器（含 .grid / .pmode / .kb-stats 等），把子卡片按顶边
聚类成「视觉行」（阈值 40px），同一行内 Δ高 > 2px 或 Δ顶边 > 1px 即判失败。
纵向堆叠（block 容器）与提示词页 .pr-wrap（左列表 + 右编辑器，刻意 align-items:start）
不在看护范围内。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _pw_compat import patch_pw_driver as _patch_pw_driver  # noqa: E402
from _ui_page import PAGE_URL, API_GLOB  # noqa: E402

_patch_pw_driver()

from playwright.sync_api import sync_playwright  # noqa: E402
from _paths import UI_CHANNEL, UI_LAUNCH_KWARGS, serve_plugin_root  # noqa: E402  # 浏览器通道见 _paths（本机 Edge / CI bundled）, serve_plugin_root

PLUGIN = pathlib.Path(__file__).resolve().parents[1]
# 刻意不等高的容器（左右分栏 master-detail），不参与判定
EXEMPT = ["pr-wrap"]
ROW_TOLERANCE = 40          # 顶边差 < 40px 视为同一行（14px 错位会被聚进同一行）


MEASURE_JS = r"""
() => {
  // 让所有页签都显示出来，一次量完（不改结构，只加 .active）
  document.querySelectorAll('.page').forEach(p => p.classList.add('active'));
  const out = [];
  for (const p of document.querySelectorAll('*')) {
    const cs = getComputedStyle(p);
    if (cs.display !== 'grid') continue;
    const kids = [...p.children].filter(
      el => el.matches('.card,.stat,.pm') && el.getBoundingClientRect().height > 1);
    if (kids.length < 2) continue;
    out.push({
      page: (p.closest('.page') || {}).id || '?',
      parent: (p.id || p.className || p.tagName) + '[' + cs.display + ']',
      items: kids.map(el => {
        const r = el.getBoundingClientRect();
        return { id: el.id || '', cls: (el.className || '').toString().slice(0, 40),
                 h: +r.height.toFixed(1), top: +r.top.toFixed(1),
                 mt: getComputedStyle(el).marginTop };
      }),
    });
  }
  return out;
}
"""


def rows_of(items: list[dict]) -> list[list[dict]]:
    """按顶边把子元素聚成视觉行。"""
    rows: list[list[dict]] = []
    for it in sorted(items, key=lambda x: x["top"]):
        if rows and it["top"] - rows[-1][0]["top"] < ROW_TOLERANCE:
            rows[-1].append(it)
        else:
            rows.append([it])
    return rows


def check_switching(page):
    # 让浏览器真实排版长短页面，比较固定背景、粘性导航与正文，覆盖流式宽度和居中限宽。
    for width in (1360, 1920):
        page.set_viewport_size({"width": width, "height": 1080})
        samples = page.evaluate("""() => ['overview','settings','overview'].map(name => {
          document.querySelector('.tab[data-page="'+name+'"]').click();
          const root = document.documentElement;
          const boxes = ['.scenery','.sky-crop svg','.mast','#display_toggle','main'].map(selector=>{
            const rect = document.querySelector(selector).getBoundingClientRect();
            return [rect.x, rect.width];
          });
          return [root.scrollHeight > root.clientHeight, boxes];
        })""")
        assert [overflow for overflow, _ in samples] == [False, True, False], samples
        assert samples[0][1] == samples[1][1] == samples[2][1], \
            f"D10 长短页切换不应挤动背景或导航 {width}: {samples}"

    # 在动画时间轴上采样，避免依赖机器的帧率和测试运行速度。
    probe = """() => {
      const inspect = (button, target) => {
        document.querySelector(button).click();
        const card = document.querySelector(target);
        if(matchMedia('(prefers-reduced-motion: reduce)').matches)
          return getComputedStyle(card).animationName === 'surface-in';
        const a = card.getAnimations().find(a=>a.animationName==='surface-in');
        if(!a) return null;
        a.pause();
        const {duration, delay} = a.effect.getTiming();
        const positions = [0,.48,.76,1].map(t=>{
          a.currentTime = delay + duration * t;
          const matrix = new DOMMatrixReadOnly(getComputedStyle(card).transform);
          return [matrix.m41,matrix.m42];
        });
        a.finish();
        return positions;
      };
      return [inspect('[data-page="console"]','#page_console .card'),
              inspect('[data-page="server"]','#server_panel_monitor .card'),
              inspect('[data-server-tab="world"]','#server_panel_world .card'),
              inspect('[data-server-tab="players"]','#server_panel_players')];
    }"""
    page.emulate_media(reduced_motion="no-preference")
    for points in page.evaluate(probe):
        assert points and all(x == 0 for x, _ in points) and \
            points[0][1] > 0 > points[1][1] and 0 < points[2][1] < abs(points[1][1]) and points[3][1] == 0, \
            f"D11 主页面与子页应轻弹归位且没有横向位移: {points}"
    page.emulate_media(reduced_motion="reduce")
    assert not any(page.evaluate(probe)), "D12 减少动态效果时不应播放卡片入场"
    page.emulate_media(reduced_motion="no-preference")
    print("[PASS] D10–D12 长短页同宽，主次页签轻弹归位，减少动态效果可用")


def main() -> int:
    with sync_playwright() as pw:
        # Playwright 默认隐藏滚动条，会掩盖经典滚动条占宽造成的横移。
        classic = dict(ignore_default_args=["--hide-scrollbars"], args=["--disable-features=OverlayScrollbar"])
        try:
            browser = pw.chromium.launch(**UI_LAUNCH_KWARGS, **classic)
        except Exception as e:  # noqa: BLE001 —— 兜底必须说出原因，否则真错误会被静默吞掉
            print(f"⚠ 通道 {UI_CHANNEL!r} 起不来（{e}），退回 playwright 自带 Chromium")
            browser = pw.chromium.launch(**classic)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.route(API_GLOB, lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"ok": True})))
        page.goto(PAGE_URL)
        page.wait_for_timeout(1200)
        check_switching(page)
        page.set_viewport_size({"width": 1440, "height": 1000})
        grids = page.evaluate(MEASURE_JS)
        page.wait_for_timeout(300)
        grids = page.evaluate(MEASURE_JS)
        browser.close()

    bad = 0
    for g in grids:
        if any(e in g["parent"] for e in EXEMPT):
            continue
        for row in rows_of(g["items"]):
            if len(row) < 2:
                continue
            dh = max(i["h"] for i in row) - min(i["h"] for i in row)
            dt = max(i["top"] for i in row) - min(i["top"] for i in row)
            ok = dh <= 2 and dt <= 1
            print(f"{'OK  ' if ok else 'FAIL'} [{g['page']}] {g['parent']} "
                  f"Δ高={dh:.1f}px Δ顶边={dt:.1f}px ({len(row)} 张)")
            if not ok:
                bad += 1
                for i in row:
                    print(f"       h={i['h']:>7} top={i['top']:>7} mt={i['mt']:>6}  {i['id'] or i['cls']}")

    total = sum(len(rows_of(g["items"])) for g in grids)
    print(f"\n检查 {len(grids)} 个网格容器，问题行 {bad} 处")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

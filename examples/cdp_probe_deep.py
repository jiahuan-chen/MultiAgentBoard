"""豆包/新版网页客户端的「输入区深度探针」。

普通探针只看全局 textarea/button；豆包这类页面：
- 输入框是 contenteditable 的 ProseMirror（.tiptap.ProseMirror）；
- 发送按钮是图标按钮，没有文字、可能没有 aria-label；
- 消息容器的 class 是混淆短名（content-xxxx）。

本脚本只读地 dump `#input-engine-container` 子树里"可能可点"的元素（button/role/aria/
data-testid/带 svg/class 像按钮），以及全页的 aria-label / data-testid / title，
用来定位发送/停止按钮。

可选 --send：先注入一条测试消息并按 Enter，等 4 秒后再 dump 消息区候选（会真的发一条消息）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CDP, find_page_target, wait_for_port  # noqa: E402

DUMP_JS = r"""
(() => {
  const brief = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      cls: (el.className || '').toString().slice(0, 100),
      aria: el.getAttribute('aria-label') || '',
      title: el.getAttribute('title') || '',
      testid: el.getAttribute('data-testid') || '',
      role: el.getAttribute('role') || '',
      type: el.getAttribute('type') || '',
      text: (el.innerText || el.value || '').trim().slice(0, 40),
      hasSvg: !!el.querySelector('svg'),
      cursor: st.cursor,
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      visible: r.width > 0 && r.height > 0 && st.visibility !== 'hidden'
    };
  };
  const root = document.querySelector('#input-engine-container')
    || document.querySelector('[aria="doc_editor"]')
    || document.querySelector('.tiptap.ProseMirror')?.parentElement?.parentElement
    || document.body;
  const all = Array.from(root.querySelectorAll('*')).filter(el => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  const interesting = all
    .map(brief)
    .filter(b => b.tag === 'button' || b.role || b.aria || b.testid || b.hasSvg
      || /send|submit|stop|btn|button|icon|toolbar|action/i.test(b.cls))
    .slice(0, 80);
  const attrs = Array.from(document.querySelectorAll('[aria-label],[data-testid],[title]'))
    .map(brief).filter(b => b.visible).slice(0, 120);
  const msgLike = Array.from(document.querySelectorAll('[class]'))
    .filter(el => /message|msg|bubble|markdown|prose|response|answer|chat-item|conversation|content-/i.test((el.className || '').toString()))
    .map(brief).filter(b => b.visible && b.text).slice(0, 60);
  const stopLike = Array.from(document.querySelectorAll('*'))
    .filter(el => /停止|停止生成|Stop/.test((el.innerText || '').trim()) && el.children.length <= 2)
    .map(brief).slice(0, 10);
  return {
    url: location.href,
    composer: (() => {
      const c = document.querySelector('.tiptap.ProseMirror') || document.querySelector('[contenteditable="true"]');
      return c ? brief(c) : null;
    })(),
    input_root: brief(root),
    interesting,
    attrs,
    msgLike,
    stopLike
  };
})()
"""

SEND_JS = r"""
(() => {
  const c = document.querySelector('.tiptap.ProseMirror') || document.querySelector('[contenteditable="true"]');
  if (!c) return 'no composer';
  c.focus();
  document.execCommand('insertText', false, '用一句话介绍你自己');
  return (c.innerText || '').slice(0, 60);
})()
"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--send", action="store_true", help="真的发一条测试消息，再 dump 消息区")
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    if not wait_for_port(args.port, timeout=5):
        print(f"端口 {args.port} 不可达")
        return 2
    target = find_page_target(args.port)
    if not target:
        print("没有 page 目标")
        return 2
    cdp = CDP(target["webSocketDebuggerUrl"])
    cdp.call("Runtime.enable")

    if args.send:
        print("== 注入测试消息 ==")
        print(cdp.evaluate(SEND_JS))
        cdp.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        cdp.call("Input.dispatchKeyEvent", {"type": "char", "key": "Enter", "text": "\r"})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        time.sleep(4.5)

    data = cdp.evaluate(DUMP_JS)
    cdp.close()

    print("\n== page ==")
    print(data.get("url"))
    print("\n== composer ==")
    print(json.dumps(data.get("composer"), ensure_ascii=False))
    print("\n== input_root ==")
    print(json.dumps(data.get("input_root"), ensure_ascii=False))
    print("\n== 输入区里可能可点的元素 ==")
    for item in data.get("interesting") or []:
        print(" ", json.dumps(item, ensure_ascii=False))
    print("\n== 全页 aria-label / data-testid / title ==")
    for item in data.get("attrs") or []:
        print(" ", json.dumps(item, ensure_ascii=False))
    print("\n== 消息区候选 ==")
    for item in data.get("msgLike") or []:
        print(" ", json.dumps(item, ensure_ascii=False))
    print("\n== 停止类文本 ==")
    for item in data.get("stopLike") or []:
        print(" ", json.dumps(item, ensure_ascii=False))

    if args.json:
        Path(args.json).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\nsaved:", args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

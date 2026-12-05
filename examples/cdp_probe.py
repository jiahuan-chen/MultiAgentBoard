"""CDP 页面探针：连上某个调试端口，dump 出「输入框 / 发送按钮 / 消息容器」的候选元素。

用途：接新厂商页面时，先跑它，把输出贴回来，据此写 adapter JSON（不改代码）。

  python examples/cdp_probe.py --port 9223
  python examples/cdp_probe.py --port 9302 --json out.json

只读：不注入、不点击，只执行 DOM 查询。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CDP, find_page_target, list_targets, wait_for_port  # noqa: E402

JS = r"""
(() => {
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
  };
  const brief = (el) => {
    const r = el.getBoundingClientRect();
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      cls: (el.className || '').toString().slice(0, 80),
      placeholder: el.getAttribute('placeholder') || '',
      aria: el.getAttribute('aria-label') || '',
      role: el.getAttribute('role') || '',
      text: (el.innerText || el.value || '').trim().slice(0, 40),
      disabled: !!el.disabled,
      visible: vis(el),
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
    };
  };
  const q = (sel) => Array.from(document.querySelectorAll(sel)).slice(0, 25).map(brief);

  const buttons = Array.from(document.querySelectorAll('button, [role="button"], a[role="button"]'))
    .slice(0, 200)
    .map(brief)
    .filter(b => b.visible && b.text);
  const sendLike = buttons.filter(b => /发送|send|提交|停止|stop|暂停/i.test(b.text + ' ' + b.aria));
  const msgLike = Array.from(document.querySelectorAll('div, article, li, section'))
    .filter(el => /message|msg|chat|bubble|markdown|answer|reply|content/i.test((el.className || '').toString()))
    .slice(0, 30)
    .map(brief);

  return {
    url: location.href,
    title: document.title,
    textareas: q('textarea'),
    inputs: q('input[type="text"], input:not([type])'),
    editables: q('[contenteditable="true"]'),
    sendLike,
    msgLike,
    bodyTextHead: (document.body.innerText || '').slice(0, 400)
  };
})()
"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--json", default="", help="把结果另存为 JSON")
    args = parser.parse_args()

    if not wait_for_port(args.port, timeout=5):
        print(f"端口 {args.port} 不可达：先确认该客户端带 --remote-debugging-port 启动")
        return 2

    targets = list_targets(args.port)
    print("targets:")
    for t in targets:
        print(" -", t.get("type"), t.get("url", "")[:100])
    target = find_page_target(args.port)
    if not target:
        print("没有 page 目标")
        return 2

    cdp = CDP(target["webSocketDebuggerUrl"])
    data = cdp.evaluate(JS)
    cdp.close()

    print("\n=== page ===")
    print(data.get("url"))
    print(data.get("title"))
    for key in ("textareas", "inputs", "editables"):
        print(f"\n=== {key} ===")
        for item in data.get(key) or []:
            print(" ", json.dumps(item, ensure_ascii=False))
    print("\n=== 发送/停止候选按钮 ===")
    for item in data.get("sendLike") or []:
        print(" ", json.dumps(item, ensure_ascii=False))
    print("\n=== 消息容器候选 ===")
    for item in data.get("msgLike") or []:
        print(" ", json.dumps(item, ensure_ascii=False))
    print("\n=== body 文本开头 ===")
    print((data.get("bodyTextHead") or "").replace("\n", " ")[:400])

    if args.json:
        Path(args.json).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\nsaved:", args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""CDP Worker 适配器（v0.8.0）：把「宿主拥有的 GUI 页面」接成控制器下的一个 Worker。

定位：不替代控制器，不另立主席。控制器仍负责轮次/匿名盲评/超时/归档；
本适配器只负责执行层：
  claim → ack → 往页面输入 prompt → 等生成完成 → 提取回答 → submit → 继续领取

完成判定（用户定调）：
  1) 先数助手消息条数（O(1)）：比注入前 +1 才说明有新回复；
  2) 再看按钮 busy 语义（发送 disabled / 出现“停止生成”/输入禁用）；
  3) count+1 且不 busy → 取文本；取完再等一拍确认哈希稳定（防尾字）；
  4) count 没变且 idle 持续 N 秒 → 视为未发出，release + 告警。

状态（不能再用心跳冒充可工作）：
  process / cdp / page / phase 四类，通过 /workers/{id}/state 上报，board 的 ready 会参考它。

用法：
  python examples/cdp_worker.py --board http://127.0.0.1:8765 --agent-id cdp_arch \
      --cdp-port 9301 --role "CDP 架构师" --capabilities answer,review,objection

前提：对应页面已经由 launcher 起来，并且带 --remote-debugging-port=9301。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp_client import CDP, CDPError, find_page_target, wait_for_port  # noqa: E402

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_STOP = threading.Event()


def _post(url: str, body: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class CDPWorker:
    def __init__(self, args: argparse.Namespace) -> None:
        self.board = args.board.rstrip("/")
        self.agent_id = args.agent_id
        self.role = args.role
        self.capabilities = [c.strip() for c in args.capabilities.split(",") if c.strip()]
        self.cdp_port = args.cdp_port
        self.wait_sec = max(0.0, min(float(args.wait_sec), 60.0))
        self.poll_sec = max(0.3, float(args.poll_sec))
        self.response_timeout = float(args.response_timeout)
        self.settle_sec = float(args.settle_sec)
        self.renew_sec = float(args.renew_sec)
        self.cdp: CDP | None = None
        self.page_ready = False
        self.busy = False
        self.phase = "init"
        self.url = (getattr(args, "url", "") or "").strip()
        # DOM adapter：接新厂商页面只改这个 JSON，不改代码
        self.adapter: dict[str, Any] = {
            "composer": "#composer",
            "send": "#send",
            "messages": ".msg.assistant",
            "busy_pattern": "停止|Stop|生成中|停止生成",
            "busy_selector": "",
        }
        if args.adapter:
            self.adapter.update(json.loads(Path(args.adapter).read_text(encoding="utf-8")))

    # ---------- 基础设施 ----------
    def log(self, msg: str, **kw: Any) -> None:
        print(f"[{self.agent_id}] {msg}" + (f" {kw}" if kw else ""), flush=True)

    def report(self, phase: str | None = None, detail: str = "", ready: bool | None = None) -> None:
        if phase:
            self.phase = phase
        state = {
            "process": True,
            "cdp": self.cdp is not None,
            "page": self.page_ready,
            "phase": self.phase,
            "busy": self.busy,
            "ready": (self.cdp is not None and self.page_ready and not self.busy) if ready is None else ready,
            "detail": detail[:200],
            "ts": time.time(),
        }
        try:
            _post(f"{self.board}/workers/{self.agent_id}/state", {"state": state}, timeout=6)
        except Exception:
            pass

    def register(self) -> None:
        while not _STOP.is_set():
            try:
                res = _post(f"{self.board}/workers/register", {
                    "agent_id": self.agent_id,
                    "role": self.role,
                    "capabilities": self.capabilities,
                    "execution_mode": "resident_bridge",
                    "scheme": "cdp",
                })
                self.log("registered", status=res.get("status"))
                return
            except Exception as exc:
                self.log("register retry", error=str(exc)[:120])
                time.sleep(2.0)

    def heartbeat_loop(self) -> None:
        while not _STOP.wait(4.0):
            try:
                _post(f"{self.board}/workers/heartbeat", {"agent_id": self.agent_id}, timeout=6)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    self.register()
            except Exception:
                pass

    def renew_loop(self, task_id: str, lease_id: str, stop: threading.Event) -> None:
        while not stop.wait(self.renew_sec):
            try:
                _post(f"{self.board}/tasks/renew", {
                    "agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id,
                    "extend_sec": max(self.renew_sec * 4, 60),
                }, timeout=8)
            except Exception:
                return

    # ---------- 页面 ----------
    def _composer_selector(self) -> str | None:
        comp = json.dumps(self.adapter["composer"])
        if self.cdp.evaluate(f"!!document.querySelector({comp})"):
            return self.adapter["composer"]
        # 没配 adapter / 配错时，退到常见输入框选择器，避免直接崩
        for cand in ("[role='textbox'][contenteditable='true']", ".tiptap.ProseMirror", "textarea"):
            if self.cdp.evaluate("!!document.querySelector(%s)" % json.dumps(cand)):
                self.log("composer fallback", selector=cand)
                self.adapter["composer"] = cand
                return cand
        return None

    def connect(self) -> None:
        if not wait_for_port(self.cdp_port, timeout=self.response_timeout):
            raise RuntimeError(f"CDP 端口 {self.cdp_port} 没有起来（launcher 没启动该 agent？）")
        target = find_page_target(self.cdp_port)
        if target is None:
            raise RuntimeError(f"端口 {self.cdp_port} 没有 page 目标")
        self.cdp = CDP(target["webSocketDebuggerUrl"], timeout=10)
        self.cdp.call("Runtime.enable")
        if self._composer_selector() is None and self.url:
            self.log("navigate to", url=self.url)
            try:
                self.cdp.call("Page.enable")
                self.cdp.call("Page.navigate", {"url": self.url})
            except Exception as exc:
                self.log("navigate failed", error=str(exc)[:120])
            time.sleep(3.0)
            self._composer_selector()
        if self._composer_selector() is None:
            page = self.cdp.evaluate("location.href") if self.cdp else "?"
            raise RuntimeError(f"页面里找不到输入框 {self.adapter['composer']}（当前页 {page}）")
        self.page_ready = True
        if not self.adapter.get("messages") or self.adapter["messages"] == ".msg.assistant":
            for cand in (".cr-markdown", "[data-role='assistant']"):
                if self.cdp.evaluate("!!document.querySelector(%s)" % json.dumps(cand)):
                    self.log("messages fallback", selector=cand)
                    self.adapter["messages"] = cand
                    break
        self.log("cdp connected", page=target.get("url", "")[:80])

    def _navigate(self, url: str) -> None:
        self.log("navigate", url=url)
        try:
            self.cdp.call("Page.enable")
            self.cdp.call("Page.navigate", {"url": url})
        except Exception as exc:
            self.log("navigate failed", error=str(exc)[:120])
            return
        deadline = time.time() + 15
        while time.time() < deadline:
            time.sleep(0.5)
            if self._composer_selector():
                self.page_ready = True
                time.sleep(0.6)
                return
        self.page_ready = False

    def _press_enter(self) -> None:
        self.cdp.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        self.cdp.call("Input.dispatchKeyEvent", {"type": "char", "key": "Enter", "text": "\r"})
        self.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})

    def _inject(self, prompt: str) -> int:
        comp = json.dumps(self.adapter["composer"])
        msgs = json.dumps(self.adapter["messages"])
        text = json.dumps(prompt)
        baseline = int(self.cdp.evaluate(
            "(() => {"
            f"  const c = document.querySelector({comp});"
            "  if (!c) return -1;"
            f"  const before = document.querySelectorAll({msgs}).length;"
            "  c.focus();"
            "  const sel = window.getSelection(); const range = document.createRange();"
            "  range.selectNodeContents(c); sel.removeAllRanges(); sel.addRange(range);"
            "  return before;"
            "})()"
        ) or 0)
        if baseline < 0:
            return -1

        inserted = False
        try:
            # CDP 的 Input.insertText 是受信任输入，React/ProseMirror 这类框架能感知
            self.cdp.call("Input.insertText", {"text": prompt})
            inserted = True
        except Exception:
            inserted = False
        if not inserted:
            self.cdp.evaluate(
                "(() => {"
                f"  const c = document.querySelector({comp});"
                "  if (!c) return false;"
                "  c.focus();"
                "  try { document.execCommand('insertText', false, " + text + "); }"
                "  catch (e) { c.innerText = " + text + "; c.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: " + text + "})); }"
                "  return true;"
                "})()"
            )
        time.sleep(0.35)

        send = self.adapter.get("send") or ""
        if send:
            click_js = (
                "(() => { const b = document.querySelector(%s);"
                "  if (b && !b.disabled) { b.click(); return true; } return false; })()" % json.dumps(send)
            )
            clicked = False
            for _ in range(12):  # 最多等 3.6s 让框架把发送键 enable
                clicked = bool(self.cdp.evaluate(click_js))
                if clicked:
                    break
                time.sleep(0.3)
            if not clicked:
                self._press_enter()
        else:
            self._press_enter()
        return baseline

    def _status(self) -> dict[str, Any]:
        send = json.dumps(self.adapter.get("send") or "")
        msgs = json.dumps(self.adapter["messages"])
        pat = json.dumps(self.adapter.get("busy_pattern") or "停止|Stop")
        busy_sel = json.dumps(self.adapter.get("busy_selector") or "")
        val = self.cdp.evaluate(
            "(() => {"
            f"  const sendSel = {send};"
            "  const s = sendSel ? document.querySelector(sendSel) : null;"
            "  const label = s ? ((s.textContent || '').trim()) : '';"
            "  const disabled = s ? !!s.disabled : false;"
            "  const bSel = " + busy_sel + ";"
            "  const bEl = bSel ? document.querySelector(bSel) : null;"
            # 有 busy_selector 时以它为准（“发送 disabled”只代表输入框为空，不代表在生成）
            f"  const busy = bSel ? (!!bEl || new RegExp({pat}).test(label)) : (disabled || new RegExp({pat}).test(label));"
            f"  return {{count: document.querySelectorAll({msgs}).length, busy, label, sendPresent: !!s, sendDisabled: disabled}};"
            "})()"
        )
        return val or {"count": 0, "busy": True, "label": ""}

    def _extract(self) -> str:
        msgs = json.dumps(self.adapter["messages"])
        return str(self.cdp.evaluate(
            "(() => { const a = document.querySelectorAll(%s);"
            "  return a.length ? (a[a.length - 1].innerText || '') : ''; })()" % msgs
        ) or "")

    def wait_done(self, baseline: int) -> str:
        """按用户定调：先数消息（O(1)），再按钮；count+1 且 idle 才取。

        done_by=stability 时（豆包这类没有停止按钮的页面）：count+1 后只看文本稳定 N 秒。
        """
        if self.adapter.get("done_by") == "stability":
            stable_sec = float(self.adapter.get("stable_sec", 3.0))
            need = max(1, int(stable_sec / self.poll_sec))
            deadline = time.time() + self.response_timeout
            stable_text = None
            ticks = 0
            while time.time() < deadline:
                st = self._status()
                count = int(st.get("count") or 0)
                if count > baseline:
                    text = self._extract()
                    if text.strip() and text == stable_text:
                        ticks += 1
                        send_idle = not st.get("sendPresent")
                        if ticks >= need and (not self.adapter.get("require_send_idle") or send_idle):
                            return text
                    else:
                        stable_text = text
                        ticks = 0
                    self.report("generating")
                time.sleep(self.poll_sec)
            raise RuntimeError(f"等待生成超时（{self.response_timeout:.0f}s）")

        deadline = time.time() + self.response_timeout
        seen_new = False
        idle_since = None
        stable_text = None
        stable_ticks = 0
        while time.time() < deadline:
            st = self._status()
            self.busy = bool(st.get("busy"))
            count = int(st.get("count") or 0)
            if count <= baseline:
                # 消息还没出来：如果持续 idle 太久，说明没发出去
                if not self.busy:
                    idle_since = idle_since or time.time()
                    if time.time() - idle_since > 8:
                        raise RuntimeError("注入后 8s 内没有产生新消息（未发送/被限流？）")
                else:
                    idle_since = None
                    self.report("generating")
                time.sleep(self.poll_sec)
                continue
            seen_new = True
            text = self._extract()
            if self.busy:
                stable_text = None
                stable_ticks = 0
                self.report("generating")
                time.sleep(self.poll_sec)
                continue
            # idle + 有新消息：再等一拍确认文本稳定（防尾字/后处理）
            if text != stable_text:
                stable_text = text
                stable_ticks = 0
            else:
                stable_ticks += 1
            if stable_ticks >= max(1, int(self.settle_sec / self.poll_sec)):
                self.busy = False
                return text
            time.sleep(self.poll_sec)
        raise RuntimeError(f"等待生成超时（{self.response_timeout:.0f}s）")

    # ---------- 任务 ----------
    def _build_prompt(self, claimed: dict[str, Any]) -> str:
        stage = claimed.get("stage")
        payload = claimed.get("payload") or {}
        head = (
            f"你是白板 Worker「{self.agent_id}」（{self.role}）。\n"
            f"阶段：{stage}。只输出一个 JSON 对象，不要代码块，不要解释。\n"
        )
        if stage == "answering":
            return head + f"\n问题：{payload.get('question')}\n评审维度：{payload.get('rubric')}\n" \
                          '输出：{"content": "完整答案 Markdown"}\n'
        if stage == "reviewing":
            return head + f"\n盲评下面匿名答案：\n{payload.get('content')}\n维度：{payload.get('rubric')}\n" \
                          '输出：{"scores": {"正确性": 8.5, "完整性": 8.0, "可执行性": 8.5}, "weaknesses": ["..."], "suggestions": ["..."]}\n'
        if stage == "merging":
            return head + f"\n问题：{payload.get('question')}\nTop2：{json.dumps(payload.get('top2'), ensure_ascii=False)}\n" \
                          f"得分榜：{json.dumps(payload.get('score_board'), ensure_ascii=False)}\n" \
                          '输出：{"final_answer": "终稿", "unresolved": [], "confidence": 0.8}\n'
        return head + f"\n问题：{payload.get('question')}\n终稿：\n{payload.get('final_answer')}\n" \
                      '输出：{"agree": true, "objections": [], "suggestions": []}\n'

    @staticmethod
    def _parse_json(text: str) -> dict[str, Any]:
        raw = text.strip()
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
        if fence:
            raw = fence.group(1)
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"回复里没有 JSON：{text[:120]!r}")
        return json.loads(raw[start:end + 1])

    def run_once(self) -> bool:
        try:
            claimed = _post(f"{self.board}/tasks/claim", {
                "agent_id": self.agent_id, "wait_sec": self.wait_sec,
            }, timeout=self.wait_sec + 15)
        except Exception as exc:
            self.report("error", detail=f"claim: {exc}")
            return False
        if not claimed.get("has_task"):
            self.report("idle")
            return False

        task_id = claimed["task_id"]
        lease_id = claimed["lease_id"]
        stage = claimed.get("stage")
        self.report("task", detail=f"claimed {task_id} {stage}")
        try:
            _post(f"{self.board}/tasks/ack", {"agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id})
        except Exception as exc:
            self.log("ack failed", error=str(exc)[:120])
            return True

        stop_renew = threading.Event()
        threading.Thread(target=self.renew_loop, args=(task_id, lease_id, stop_renew), daemon=True).start()
        try:
            fresh = self.adapter.get("fresh_url")
            if fresh:
                # 有些页面连续程序化发送后会卡死（豆包会话页），每题从新会话开始最稳
                self._navigate(str(fresh))
                if not self.page_ready:
                    raise RuntimeError(f"导航到 {fresh} 后找不到输入框")
            prompt = self._build_prompt(claimed)
            baseline = self._inject(prompt)
            if baseline < 0:
                raise RuntimeError("页面注入失败（#composer/#send 缺失）")
            self.report("generating", detail=f"baseline={baseline}")
            text = self.wait_done(baseline)
            try:
                payload = self._parse_json(text)
            except Exception:
                # 真实聊天页有时不按 JSON 回复：能无损降级的先降级，评审/异议仍要求结构化
                if stage == "answering" and len(text.strip()) >= 10:
                    payload = {"content": text.strip()}
                    self.log("answer_fallback_text", task_id=task_id)
                elif stage == "merging" and text.strip():
                    payload = {"final_answer": text.strip(), "unresolved": [], "confidence": 0.6}
                    self.log("merge_fallback_text", task_id=task_id)
                else:
                    raise
            _post(f"{self.board}/tasks/submit", {
                "agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id, "payload": payload,
            })
            self.log("task_done", task_id=task_id, stage=stage)
            self.report("idle")
        except Exception as exc:
            self.log("task_failed", task_id=task_id, error=str(exc)[:200])
            try:
                _post(f"{self.board}/tasks/release", {
                    "agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id,
                })
            except Exception:
                pass
            self.busy = False
            self.report("idle", detail=f"failed: {exc}")
        finally:
            stop_renew.set()
        return True

    def run(self) -> int:
        self.register()
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        while not _STOP.is_set():
            try:
                if self.cdp is None or not self.page_ready:
                    self.connect()
                worked = self.run_once()
                if not worked:
                    time.sleep(0.3)
            except CDPError as exc:
                self.log("cdp error", error=str(exc)[:160])
                self.page_ready = False
                self.cdp = None
                self.report("cdp_lost", detail=str(exc)[:160])
                time.sleep(2.0)
            except Exception as exc:
                self.log("loop error", error=str(exc)[:160])
                time.sleep(2.0)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CDP Worker（GUI 执行适配器）")
    parser.add_argument("--board", default="http://127.0.0.1:8765")
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--cdp-port", type=int, required=True)
    parser.add_argument("--role", default="CDP Worker")
    parser.add_argument("--capabilities", default="answer,review,objection")
    parser.add_argument("--adapter", default="", help="DOM adapter JSON：composer/send/messages/busy_pattern/busy_selector")
    parser.add_argument("--url", default="", help="连上后若找不到输入框，先导航到这个地址（例如 https://www.workbuddy.cn/app）")
    parser.add_argument("--selftest", default="", help="只注入一条 prompt 并打印提取结果，不接 board")
    parser.add_argument("--wait-sec", type=float, default=30.0)
    parser.add_argument("--poll-sec", type=float, default=0.8)
    parser.add_argument("--settle-sec", type=float, default=1.5, help="取文本前额外确认稳定的时长")
    parser.add_argument("--response-timeout", type=float, default=180.0)
    parser.add_argument("--renew-sec", type=float, default=20.0)
    args = parser.parse_args()

    worker = CDPWorker(args)

    if args.selftest:
        worker.connect()
        baseline = worker._inject(args.selftest)
        print("baseline assistant count:", baseline)
        text = worker.wait_done(baseline)
        print("=== extracted ===")
        print(text)
        return 0

    def _stop(signum, frame):  # noqa: ANN001
        _STOP.set()

    import signal
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    return worker.run()


if __name__ == "__main__":
    raise SystemExit(main())

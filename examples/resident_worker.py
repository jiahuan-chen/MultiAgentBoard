"""会话驻留 Worker（v0.7.0）——**长轮询由宿主程序维持**，不依赖 Agent 自己持续运行。

设计原则（用户定调）：
- 宿主进程负责 register / heartbeat / **长轮询 claim（wait_sec≤60）** / 租约续期 / 提交；
- Agent 只是「执行器」：每个任务被调用一次（CLI / MCP / API / mock），输出交给宿主提交；
- 会话驻留：宿主把每个任务与输出追加到 `<session-dir>/session.jsonl`，并把上下文（最近若干轮）
  写进 prompt 文件，执行器可据此延续同一会话；
- 执行期间宿主持续 renew，任务不会因为「Agent 想得久」被回收；执行失败/超时则 release，回到池子。

用法（mock，一条命令起一个常驻 Worker）：
  python examples/resident_worker.py --server http://127.0.0.1:8765 \\
      --agent-id res_arch --role "常驻架构师" --capabilities answer,review,objection \\
      --session-dir .\\state\\res_arch --executor-mock

接真实 CLI（示例占位符：{prompt_file} {task_file} {output_file} {agent_id} {stage}）：
  python examples/resident_worker.py --agent-id dsh_res --role "DSH 驻留" \\
      --executor-cmd "dsh exec --prompt {prompt_file} --out {output_file}"

协议：见 README_MULTI_AGENT.md「会话驻留 Worker」。
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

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


class ResidentWorker:
    def __init__(self, args: argparse.Namespace) -> None:
        self.server = args.server.rstrip("/")
        self.agent_id = args.agent_id
        self.role = args.role
        self.capabilities = [c.strip() for c in args.capabilities.split(",") if c.strip()]
        self.session_dir = Path(args.session_dir) if args.session_dir else Path(".session") / self.agent_id
        self.wait_sec = max(0.0, min(float(args.wait_sec), 60.0))
        self.renew_sec = max(1.0, float(args.renew_sec))
        self.executor_cmd = args.executor_cmd
        self.executor_stdout = args.executor_stdout
        self.executor_timeout = float(args.executor_timeout)
        self.executor_sleep = float(args.executor_sleep)
        self.use_mock = args.executor_mock
        self.run_id = (args.run_id or "").strip() or None
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.session_dir / "session.jsonl"

    # ---------- 基础协议 ----------
    def log(self, msg: str, **kw: Any) -> None:
        line = {"ts": time.time(), "agent_id": self.agent_id, "msg": msg, **kw}
        print(f"[{self.agent_id}] {msg}" + (f" {kw}" if kw else ""), flush=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def register(self) -> None:
        while not _STOP.is_set():
            try:
                res = _post(f"{self.server}/workers/register", {
                    "agent_id": self.agent_id,
                    "role": self.role,
                    "capabilities": self.capabilities,
                    "execution_mode": "resident_bridge",
                    "scheme": "worker",
                })
                self.log("registered", status=res.get("status"))
                return
            except Exception as exc:
                self.log("register retry", error=str(exc)[:120])
                time.sleep(2.0)

    def heartbeat_loop(self) -> None:
        while not _STOP.wait(4.0):
            try:
                _post(f"{self.server}/workers/heartbeat", {"agent_id": self.agent_id}, timeout=8)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    self.register()
            except Exception as exc:
                self.log("heartbeat error", error=str(exc)[:120])

    def renew_loop(self, task_id: str, lease_id: str, stop: threading.Event) -> None:
        """宿主维持租约：执行器跑多久，就续多久（Agent 不需要自己保活）。"""
        while not stop.wait(self.renew_sec):
            try:
                res = _post(f"{self.server}/tasks/renew", {
                    "agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id,
                    "extend_sec": max(self.renew_sec * 4, 60),
                }, timeout=8)
                if not res.get("ok"):
                    return
            except Exception:
                return

    # ---------- 执行器 ----------
    def _build_prompt(self, claimed: dict[str, Any]) -> str:
        stage = claimed.get("stage")
        payload = claimed.get("payload") or {}
        history = self._recent_session(6)
        head = (
            f"你是常驻 Worker「{self.agent_id}」（{self.role}）。\n"
            f"当前阶段：{stage}。\n"
            "只输出一个 JSON 对象，不要 Markdown 代码块，不要多余解释。\n"
        )
        if history:
            head += "\n[最近会话]\n" + "\n".join(history) + "\n"
        if stage == "answering":
            return head + (
                f"\n任务：回答下面的问题。\n问题：{payload.get('question')}\n"
                f"评审维度：{payload.get('rubric')}\n"
                '输出：{"content": "完整答案 Markdown"}（正文至少 80 字）\n'
            )
        if stage == "reviewing":
            return head + (
                f"\n任务：盲评下面这份匿名答案。\n答案（{claimed.get('payload', {}).get('answer_id')}）：\n"
                f"{payload.get('content')}\n"
                f"维度：{payload.get('rubric')}\n"
                '输出：{"scores": {"正确性": 8.5, "完整性": 8.0, "可执行性": 8.5}, '
                '"weaknesses": ["..."], "suggestions": ["..."]}\n'
            )
        if stage == "merging":
            return head + (
                f"\n任务：终审合并。\n问题：{payload.get('question')}\n"
                f"Top2：{json.dumps(payload.get('top2'), ensure_ascii=False)}\n"
                f"得分榜：{json.dumps(payload.get('score_board'), ensure_ascii=False)}\n"
                f"评审意见：{json.dumps(payload.get('feedback'), ensure_ascii=False)}\n"
                '输出：{"final_answer": "终稿 Markdown", "unresolved": ["..."], "confidence": 0.8}\n'
            )
        return head + (
            f"\n任务：异议检查。\n问题：{payload.get('question')}\n"
            f"终稿：\n{payload.get('final_answer')}\n"
            '输出：{"agree": true, "objections": ["..."], "suggestions": ["..."]}\n'
        )

    def _recent_session(self, n: int) -> list[str]:
        log = self.session_dir / "session.jsonl"
        if not log.exists():
            return []
        lines = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()][-n:]
        out: list[str] = []
        for ln in lines:
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            if rec.get("msg") == "task_done":
                out.append(f"- [{rec.get('stage')}] 任务 {rec.get('task_id')}：{str(rec.get('summary', ''))[:200]}")
        return out

    def _mock_payload(self, claimed: dict[str, Any]) -> dict[str, Any]:
        stage = claimed.get("stage")
        payload = claimed.get("payload") or {}
        if stage == "answering":
            return {"content": f"常驻 Worker {self.agent_id} 的独立答案：{payload.get('question', '')[:300]}"}
        if stage == "reviewing":
            return {
                "scores": {dim: 8.0 for dim in (payload.get("rubric") or ["正确性", "完整性", "可执行性"])},
                "weaknesses": ["常驻 Worker 自动评审，结论偏保守"],
                "suggestions": ["建议人工复核关键结论"],
            }
        if stage == "merging":
            return {"final_answer": "常驻 Worker 合并稿（mock）", "unresolved": [], "confidence": 0.6}
        return {"agree": True, "objections": [], "suggestions": []}

    def _run_executor(self, claimed: dict[str, Any], task_file: Path, prompt_file: Path, output_file: Path) -> dict[str, Any]:
        if self.use_mock:
            time.sleep(self.executor_sleep)
            return self._mock_payload(claimed)
        template = self.executor_cmd.format(
            prompt_file=str(prompt_file),
            task_file=str(task_file),
            output_file=str(output_file),
            agent_id=self.agent_id,
            stage=claimed.get("stage"),
        )
        cmd = shlex.split(template)
        env = dict(os.environ)
        env.update({
            "MAB_TASK_FILE": str(task_file),
            "MAB_PROMPT_FILE": str(prompt_file),
            "MAB_OUTPUT_FILE": str(output_file),
            "MAB_AGENT_ID": self.agent_id,
            "MAB_STAGE": str(claimed.get("stage")),
        })
        start = time.time()
        proc = subprocess.run(cmd, cwd=str(self.session_dir), env=env, capture_output=True,
                              text=True, encoding="utf-8", timeout=self.executor_timeout)
        if self.executor_stdout:
            return json.loads(proc.stdout)
        if not output_file.exists():
            raise RuntimeError(f"executor 未产出 {output_file}（rc={proc.returncode}, stderr={proc.stderr[:200]}）")
        return json.loads(output_file.read_text(encoding="utf-8"))

    # ---------- 主循环 ----------
    def _validate(self, stage: str, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            raise ValueError("executor 输出不是 JSON 对象")
        if stage == "answering" and not str(data.get("content", "")).strip():
            raise ValueError("answering 缺少 content")
        if stage == "merging" and not str(data.get("final_answer", "")).strip():
            raise ValueError("merging 缺少 final_answer")

    def run_once(self) -> bool:
        body: dict[str, Any] = {"agent_id": self.agent_id, "wait_sec": self.wait_sec}
        if self.run_id:
            body["run_id"] = self.run_id
        claimed = _post(f"{self.server}/tasks/claim", body, timeout=self.wait_sec + 15)
        if not claimed.get("has_task"):
            return False
        task_id = claimed["task_id"]
        lease_id = claimed["lease_id"]
        stage = claimed.get("stage")
        try:
            _post(f"{self.server}/tasks/ack", {"agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id})
        except Exception as exc:
            self.log("ack failed", task_id=task_id, error=str(exc)[:120])
            return True

        task_file = self.session_dir / f"task-{task_id}.json"
        task_file.write_text(json.dumps(claimed, ensure_ascii=False, indent=2), encoding="utf-8")
        prompt_file = self.session_dir / f"prompt-{task_id}.txt"
        prompt_file.write_text(self._build_prompt(claimed), encoding="utf-8")
        output_file = self.session_dir / f"output-{task_id}.json"
        if output_file.exists():
            output_file.unlink()

        stop_renew = threading.Event()
        threading.Thread(target=self.renew_loop, args=(task_id, lease_id, stop_renew), daemon=True).start()
        self.log("task_start", task_id=task_id, stage=stage, run_id=claimed.get("run_id"))
        try:
            payload = self._run_executor(claimed, task_file, prompt_file, output_file)
            self._validate(stage, payload)
            res = _post(f"{self.server}/tasks/submit", {
                "agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id, "payload": payload,
            })
            self.log("task_done", task_id=task_id, stage=stage, summary=str(payload)[:160],
                     next_stage=res.get("stage"))
        except Exception as exc:
            self.log("task_failed", task_id=task_id, stage=stage, error=str(exc)[:200])
            try:
                _post(f"{self.server}/tasks/release", {"agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id})
                self.log("task_released", task_id=task_id)
            except Exception:
                pass
        finally:
            stop_renew.set()
        return True

    def run(self) -> int:
        self.register()
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        self.log("resident worker started", wait_sec=self.wait_sec, renew_sec=self.renew_sec,
                 executor=("mock" if self.use_mock else self.executor_cmd))
        while not _STOP.is_set():
            try:
                worked = self.run_once()
                if not worked:
                    time.sleep(0.5)
            except urllib.error.HTTPError as exc:
                if exc.code == 403:
                    self.register()
                time.sleep(1.0)
            except Exception as exc:
                self.log("loop error", error=str(exc)[:200])
                time.sleep(2.0)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="会话驻留 Worker（宿主维持长轮询）")
    parser.add_argument("--server", default="http://127.0.0.1:8765")
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--role", default="常驻 Worker")
    parser.add_argument("--capabilities", default="answer,review,objection")
    parser.add_argument("--session-dir", default="")
    parser.add_argument("--run-id", default="", help="只服务指定 run（默认接所有 run）")
    parser.add_argument("--wait-sec", type=float, default=60.0, help="宿主长轮询秒数（≤60）")
    parser.add_argument("--renew-sec", type=float, default=20.0, help="执行期间续租间隔")
    parser.add_argument("--executor-cmd", default="", help="执行器命令模板，占位符 {prompt_file} 等")
    parser.add_argument("--executor-stdout", action="store_true", help="用执行器 stdout 当 JSON 输出")
    parser.add_argument("--executor-timeout", type=float, default=600.0)
    parser.add_argument("--executor-sleep", type=float, default=0.0, help="mock 执行器模拟耗时")
    parser.add_argument("--executor-mock", action="store_true")
    args = parser.parse_args()
    if not args.executor_mock and not args.executor_cmd:
        parser.error("需要 --executor-cmd 或 --executor-mock")
    if not args.session_dir:
        args.session_dir = str(Path(".session") / args.agent_id)

    worker = ResidentWorker(args)

    def _stop(signum, frame):  # noqa: ANN001
        _STOP.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    return worker.run()


if __name__ == "__main__":
    raise SystemExit(main())

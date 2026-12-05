"""Doubao 桥接 Worker：接入 127.0.0.1:8765 任务队列。

职责边界（遵守 D:\Documents\knowledge\AGENTS.md）：
- 只做 注册 / 心跳 / 领任务 / 交任务 四件事。
- 答案一律由豆包本人写入 answers/<task_id>.json，本脚本绝不生成 mock、绝不代答。
- 不写知识库 wiki/raw，归档由控制器统一落 inbox。

用法：
  python doubao_worker_bridge.py --agent-id doubao --role "知识管理与学习体系顾问" --workdir <状态目录>
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(url: str, body: dict, timeout: int = 15) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class Bridge:
    def __init__(self, server: str, agent_id: str, role: str, capabilities: list[str], workdir: Path, release_after: float = 45.0, execution_mode: str = "human_in_loop"):
        self.base = server.rstrip("/")
        self.agent_id = agent_id
        self.role = role
        self.capabilities = capabilities
        self.release_after = release_after
        self.execution_mode = execution_mode
        self.pending = workdir / "pending"
        self.answers = workdir / "answers"
        self.done = workdir / "done"
        self.expired = workdir / "expired"
        for d in (self.pending, self.answers, self.done, self.expired):
            d.mkdir(parents=True, exist_ok=True)
        self.log_path = workdir / "bridge.log"
        self.remind_path = workdir / "REMINDERS.md"
        self.resume_path = workdir / "RESUME"
        self.human_wait: set[str] = set()
        self.paused = False
        self.stop = threading.Event()

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def register(self) -> None:
        res = post(f"{self.base}/workers/register", {
            "agent_id": self.agent_id,
            "role": self.role,
            "capabilities": self.capabilities,
            "execution_mode": self.execution_mode,
        })
        self.log(f"registered -> {res}")

    def heartbeat_loop(self) -> None:
        while not self.stop.wait(4.0):
            try:
                post(f"{self.base}/workers/heartbeat", {"agent_id": self.agent_id})
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    try:
                        self.register()
                    except Exception:
                        pass
            except Exception as exc:
                self.log(f"heartbeat error: {exc}")

    def wait_answer(self, task_id: str, deadline: float, renew: dict | None = None) -> dict | None:
        path = self.answers / f"{task_id}.json"
        last_renew = time.time()
        while time.time() < deadline:
            if path.exists():
                try:
                    with open(path, encoding="utf-8") as f:
                        return json.load(f)
                except (json.JSONDecodeError, OSError):
                    pass  # 文件可能还在写，下一轮再读
            if renew and (time.time() - last_renew) >= renew.get("interval", 120):
                try:
                    post(f"{self.base}/tasks/renew", {"agent_id": renew["agent"], "task_id": renew["task"], "lease_id": renew["lease"]})
                    last_renew = time.time()
                except Exception:
                    pass
            time.sleep(0.5)
        return None

    def _remind(self, task_id: str, run_id: str | None, stage: str) -> None:
        line = (f"- [{time.strftime('%Y-%m-%d %H:%M:%S')}] run={run_id} task={task_id} stage={stage} "
                f"已主动 release 回池并暂停领取。**请手动唤醒豆包**：写入 answers/{task_id}.json 后桥接自动恢复提交；"
                f"或 touch RESUME 文件恢复领取。\n")
        with open(self.remind_path, "a", encoding="utf-8") as f:
            f.write(line)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.register()
                break
            except Exception as exc:
                self.log(f"waiting for controller: {exc}")
                time.sleep(2)

        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        self.log("bridge online, polling tasks")

        while not self.stop.is_set():
            # 暂停领取：等待人工唤醒（写答案文件）或 RESUME 标志；心跳保持，不注销不离会
            if self.paused:
                if self.resume_path.exists():
                    try:
                        self.resume_path.unlink()
                    except OSError:
                        pass
                    self.paused = False
                    self.log("resumed by RESUME flag")
                elif any((self.answers / f"{t}.json").exists() for t in self.human_wait):
                    self.paused = False
                    self.log("answer file appeared, resuming to submit")
                else:
                    time.sleep(1.0)
                    continue
            try:
                claimed = post(f"{self.base}/tasks/claim", {"agent_id": self.agent_id})
            except urllib.error.HTTPError as exc:
                if exc.code == 403:
                    try:
                        self.register()
                    except Exception:
                        pass
                time.sleep(1.0)
                continue
            except Exception as exc:
                self.log(f"claim error: {exc}")
                time.sleep(1.5)
                continue

            if not claimed.get("has_task"):
                time.sleep(1.0)
                continue

            task_id = claimed["task_id"]
            lease_id = claimed["lease_id"]
            stage = claimed["stage"]
            task_file = self.pending / f"{task_id}.json"
            with open(task_file, "w", encoding="utf-8") as f:
                json.dump(claimed, f, ensure_ascii=False, indent=2)
            lease_deadline = float(claimed.get("lease_expires_at") or (time.time() + 55)) - 3.0
            # v0.4: claim 只是拿到题，ACK 才进入 running 并开始执行计时
            try:
                ack = post(f"{self.base}/tasks/ack", {"agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id})
                lease_deadline = float(ack.get("lease_expires_at") or (time.time() + 55)) - 3.0
                self.log(f"acked task={task_id} exec_timeout={ack.get('exec_timeout_sec')}s")
            except Exception as exc:
                self.log(f"ack failed: {exc}; fall back to claim lease")
            deadline = lease_deadline if self.release_after <= 0 else min(lease_deadline, time.time() + self.release_after)
            self.log(f"claimed task={task_id} run={claimed.get('run_id')} stage={stage} lease={lease_id} deadline_in={deadline - time.time():.0f}s; waiting for doubao answer")

            try:
                payload = self.wait_answer(task_id, deadline, renew={"agent": self.agent_id, "task": task_id, "lease": lease_id, "interval": 120})
                if payload is None:
                    # 改进：N 秒无答案主动 release 回池（P0）+ 暂停领取 + 提醒人工唤醒，避免空转重领循环
                    try:
                        post(f"{self.base}/tasks/release", {"agent_id": self.agent_id, "task_id": task_id, "lease_id": lease_id})
                    except Exception as exc:
                        self.log(f"release failed (will fall back to lease expiry): {exc}")
                    self.human_wait.add(task_id)
                    self.paused = True
                    self._remind(task_id, claimed.get("run_id"), stage)
                    os.replace(task_file, self.expired / f"{task_id}.json")
                    self.log(f"task={task_id} no answer in {self.release_after:.0f}s -> released + paused; reminder written, waiting for human wake")
                    continue

                self.log(f"task={task_id} answer file found, submitting")
                res = post(f"{self.base}/tasks/submit", {
                    "agent_id": self.agent_id,
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "payload": payload,
                })
                self.log(f"submitted task={task_id} -> {res.get('stage')}")
                self.human_wait.discard(task_id)
                os.replace(task_file, self.done / f"{task_id}.json")
                ans = self.answers / f"{task_id}.json"
                if ans.exists():
                    os.replace(ans, self.done / f"{task_id}.answer.json")
            except Exception as exc:
                self.log(f"task={task_id} processing failed: {exc}\n{traceback.format_exc()}")
                try:
                    if task_file.exists():
                        os.replace(task_file, self.expired / f"{task_id}.json")
                except Exception:
                    pass


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--server", default="http://127.0.0.1:8765")
    p.add_argument("--agent-id", default="doubao")
    p.add_argument("--role", default="知识管理与学习体系顾问")
    p.add_argument("--capabilities", default="answer,review,objection")
    p.add_argument("--workdir", required=True)
    p.add_argument("--release-after", type=float, default=0.0, help="0=等到执行租约到期(期间自动续期,适合人在环); >0=N秒无答案主动release+暂停+提醒")
    p.add_argument("--execution-mode", default="human_in_loop", choices=["human_in_loop", "resident_bridge"], help="v0.4 执行形态标注")
    args = p.parse_args()
    bridge = Bridge(args.server, args.agent_id, args.role,
                    [c.strip() for c in args.capabilities.split(",") if c.strip()],
                    Path(args.workdir), release_after=args.release_after, execution_mode=args.execution_mode)
    try:
        bridge.run()
    except KeyboardInterrupt:
        bridge.stop.set()


if __name__ == "__main__":
    main()
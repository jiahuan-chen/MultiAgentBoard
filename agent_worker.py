"""
Active HTTP Agent Worker for the Task-Queue Whiteboard Controller.
1. Registers agent_id, role, and capabilities via POST /workers/register
2. Sends periodic heartbeats via POST /workers/heartbeat
3. Claims eligible tasks with lease via POST /tasks/claim
4. Executes via OpenAI-compatible API (env OPENAI_API_KEY) or --mock test mode
5. Submits results with task_id + lease_id via POST /tasks/submit

Examples:
  1. Start all default workers + merger in real API mode:
     $env:OPENAI_API_KEY="sk-..."
     python agent_worker.py --all

  2. Start one specialized worker:
     python agent_worker.py --agent-id agent_arch --role "系统架构师" --capabilities answer,review,objection

  3. Test active worker protocol without an API key:
     python agent_worker.py --all --mock
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from multi_agent_orchestrator import AgentConfig, OpenAICompatibleAdapter


def _read_bridge_state(path: str | None) -> dict[str, Any]:
    """v0.6.0 P2：读取控制桥共享状态（paused/offline/reclaim_seq/force_heartbeat_seq）。"""
    if not path:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _update_bridge_state(path: str | None, **kw: Any) -> None:
    if not path:
        return
    p = Path(path)
    try:
        cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        cur = {}
    cur.update(kw)
    cur["updated_at"] = time.time()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as exc:
        print(f"[bridge] write state failed: {exc}")


DEFAULT_PARTICIPANTS = [
    ("agent_arch", "系统架构师", ["answer", "review", "objection"]),
    ("agent_perf", "性能优化专家", ["answer", "review", "objection"]),
    ("agent_sec", "安全与稳定性专家", ["answer", "review", "objection"]),
    ("agent_dba", "数据与存储专家", ["answer", "review", "objection"]),
]
DEFAULT_MERGER = ("merger", "终审合并专家", ["merge"])

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _extract_json(raw: str) -> dict[str, Any]:
    """Parses JSON even if wrapped in markdown code fences."""
    text = raw.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1)
    return json.loads(text)


def _post_json(url: str, body: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _build_prompt(stage: str, payload: dict[str, Any], role: str) -> tuple[str, bool]:
    if stage == "answering":
        return (
            f"你的角色是「{role}」。请独立给出结构化、可落地的解决方案。\n"
            f"问题：{payload['question']}\n"
            f"评审维度：{', '.join(payload['rubric'])}",
            False,
        )

    if stage == "reviewing":
        return (
            f"你的角色是「{role}」，现在进行严格盲评（作者身份已隐藏）。\n"
            "请按 0-10 分对「正确性」「完整性」「可执行性」打分，并输出严格 JSON：\n"
            '{"scores":{"正确性":8.5,"完整性":8.0,"可执行性":8.5},'
            '"weaknesses":["..."],"suggestions":["..."],"rank":1}\n'
            f"待评匿名答案：{json.dumps(payload, ensure_ascii=False)}",
            True,
        )

    if stage == "merging":
        return (
            "你是终审合并 Agent（Merger）。请吸收 Top2 答案的优势与全部改进意见，输出严格 JSON：\n"
            '{"final_answer":"完整终稿 Markdown","unresolved":["未决争议点"],"confidence":0.88}\n'
            f"问题：{payload['question']}\n"
            f"得分榜：{json.dumps(payload['score_board'], ensure_ascii=False)}\n"
            f"Top2 答案：{json.dumps(payload['top2'], ensure_ascii=False)}\n"
            f"全部评语：{json.dumps(payload['feedback'], ensure_ascii=False)}",
            True,
        )

    # stage == "objecting"
    return (
        f"你的角色是「{role}」。请审查终审成稿是否存在遗漏、事实错误或落地风险，输出严格 JSON：\n"
        '{"agree":true,"objections":["如有异议请写明，无则空数组"],"suggestions":["可选补充建议"]}\n'
        f"问题：{payload['question']}\n"
        f"终审成稿：\n{payload['final_answer']}\n"
        f"未决问题：{json.dumps(payload['unresolved'], ensure_ascii=False)}",
        True,
    )


def _mock_response(stage: str, payload: dict[str, Any], agent_id: str) -> dict[str, Any]:
    if stage == "answering":
        return {
            "content": (
                f"[{agent_id} 主动 Worker 作答]\n"
                f"针对「{payload['question']}」：\n"
                "1. 主动 Worker 启动后登记能力并维持心跳，通过租约队列安全领取任务。\n"
                "2. 终审通过后由控制器统一将全流程报告写入 Obsidian inbox。"
            )
        }
    if stage == "reviewing":
        return {
            "scores": {
                "正确性": round(random.uniform(7.5, 9.5), 1),
                "完整性": round(random.uniform(7.5, 9.5), 1),
                "可执行性": round(random.uniform(7.5, 9.5), 1),
            },
            "weaknesses": ["可补充 Worker 重连后的幂等校验细节"],
            "suggestions": ["增加租约续期或超时指标监控"],
            "rank": random.randint(1, 3),
        }
    if stage == "merging":
        return {
            "final_answer": (
                "### 综合终稿（任务队列 + 主动 Worker 模式）\n"
                "1. **协议同步**：所有 Worker 启动时统一注册到 `/workers/register` 并保活心跳。\n"
                "2. **容错与盲评**：每份任务带租约，掉线可自动重分配；盲评阶段仅下发匿名编号。\n"
                "3. **Obsidian 归档**：由控制器在全员异议检查完成后落盘至 `inbox`。"
            ),
            "unresolved": ["长耗时推理下的动态租约续期接口（可选扩展）"],
            "confidence": 0.92,
        }
    return {
        "agree": True,
        "objections": [],
        "suggestions": [f"{agent_id} 审查通过"],
    }


class ActiveWorkerRunner:
    def __init__(
        self,
        agent: AgentConfig,
        capabilities: list[str],
        server_url: str,
        use_mock: bool,
        poll_interval: float,
        heartbeat_interval: float,
        bridge_state: str | None = None,
    ) -> None:
        self.agent = agent
        self.capabilities = capabilities
        self.server_url = server_url.rstrip("/")
        self.use_mock = use_mock
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.bridge_state = bridge_state
        # v0.6.1：控制字段归 bridge（state 文件），运行字段归 worker（runtime 文件），避免读改写互相覆盖
        self.bridge_runtime = (bridge_state + ".runtime.json") if bridge_state else None
        self._seen_reclaim = 0
        self._seen_force_heartbeat = 0
        self.adapter = OpenAICompatibleAdapter()
        self.stop_event = threading.Event()

    def register(self) -> None:
        res = _post_json(
            f"{self.server_url}/workers/register",
            {
                "agent_id": self.agent.agent_id,
                "role": self.agent.role,
                "capabilities": self.capabilities,
            },
        )
        print(f"[{self.agent.agent_id}] registered ({self.agent.role}, caps={self.capabilities}) -> {res}")

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.wait(self.heartbeat_interval):
            try:
                _post_json(
                    f"{self.server_url}/workers/heartbeat",
                    {"agent_id": self.agent.agent_id},
                )
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    try:
                        self.register()
                    except Exception:
                        pass
            except Exception as exc:
                print(f"[{self.agent.agent_id}] heartbeat error: {exc}")

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.register()
                break
            except Exception as exc:
                print(f"[{self.agent.agent_id}] waiting for controller ({exc})...")
                time.sleep(1.5)

        hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        hb_thread.start()

        # v0.6.1：用磁盘上的 baseline 初始化序号，避免重启后把历史 reclaim 当成新指令
        baseline = _read_bridge_state(self.bridge_state)
        self._seen_reclaim = int(baseline.get("reclaim_seq") or 0)
        self._seen_force_heartbeat = int(baseline.get("force_heartbeat_seq") or 0)

        while not self.stop_event.is_set():
            # v0.6.0 P2：遵守控制桥状态（pause / offline / force_heartbeat）
            state = _read_bridge_state(self.bridge_state)
            if state:
                if state.get("offline"):
                    time.sleep(max(self.poll_interval, 2.0))
                    continue
                if state.get("paused"):
                    time.sleep(max(self.poll_interval, 1.0))
                    continue
                fb = int(state.get("force_heartbeat_seq") or 0)
                if fb > self._seen_force_heartbeat:
                    self._seen_force_heartbeat = fb
                    try:
                        _post_json(f"{self.server_url}/workers/heartbeat", {"agent_id": self.agent.agent_id})
                    except Exception as exc:
                        print(f"[{self.agent.agent_id}] forced heartbeat failed: {exc}")
            try:
                claimed = _post_json(
                    f"{self.server_url}/tasks/claim",
                    {"agent_id": self.agent.agent_id},
                )
            except urllib.error.HTTPError as exc:
                if exc.code == 403:
                    try:
                        self.register()
                    except Exception:
                        pass
                time.sleep(self.poll_interval)
                continue
            except Exception as exc:
                print(f"[{self.agent.agent_id}] claim error: {exc}")
                time.sleep(max(self.poll_interval, 1.5))
                continue

            if not claimed.get("has_task"):
                time.sleep(self.poll_interval)
                continue

            task_id = claimed["task_id"]
            lease_id = claimed["lease_id"]
            run_id = claimed["run_id"]
            stage = claimed["stage"]
            task_payload = claimed["payload"]
            print(f"[{self.agent.agent_id}] claimed task={task_id} run={run_id} stage={stage}")
            _update_bridge_state(self.bridge_runtime, current_task=task_id, lease_id=lease_id, last_error=None)

            # v0.6.0 P2：bridge 要求 reclaim 时立刻还书（在下一次生成前处理）
            state2 = _read_bridge_state(self.bridge_state)
            if int(state2.get("reclaim_seq") or 0) > self._seen_reclaim:
                self._seen_reclaim = int(state2.get("reclaim_seq") or 0)
                try:
                    _post_json(
                        f"{self.server_url}/tasks/release",
                        {"agent_id": self.agent.agent_id, "task_id": task_id, "lease_id": lease_id},
                    )
                    print(f"[{self.agent.agent_id}] task={task_id} released by bridge reclaim")
                except Exception as exc:
                    print(f"[{self.agent.agent_id}] reclaim release failed: {exc}")
                _update_bridge_state(self.bridge_runtime, current_task=None, lease_id=None)
                continue

            # v0.4 ACK：领到题先确认“开始干”，否则 30s 无 ACK 会被监督器判为假在线
            try:
                _post_json(
                    f"{self.server_url}/tasks/ack",
                    {"agent_id": self.agent.agent_id, "task_id": task_id, "lease_id": lease_id},
                )
            except Exception as exc:
                print(f"[{self.agent.agent_id}] ack failed: {exc}")

            try:
                if self.use_mock:
                    result_payload = _mock_response(stage, task_payload, self.agent.agent_id)
                else:
                    prompt, json_mode = _build_prompt(stage, task_payload, self.agent.role)
                    raw = self.adapter.generate(self.agent, prompt, json_mode=json_mode)
                    result_payload = {"content": raw} if stage == "answering" else _extract_json(raw)

                sub_res = _post_json(
                    f"{self.server_url}/tasks/submit",
                    {
                        "agent_id": self.agent.agent_id,
                        "task_id": task_id,
                        "lease_id": lease_id,
                        "payload": result_payload,
                    },
                )
                print(f"[{self.agent.agent_id}] submitted task={task_id} -> stage={sub_res['stage']}")
                _update_bridge_state(self.bridge_runtime, current_task=None, lease_id=None, last_error=None)
            except Exception as exc:
                print(f"[{self.agent.agent_id}] task={task_id} failed: {exc}")
                _update_bridge_state(self.bridge_runtime, last_error=str(exc)[:200])
                time.sleep(self.poll_interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Active HTTP Agent Worker")
    parser.add_argument("--server", default="http://127.0.0.1:8765", help="Controller base URL")
    parser.add_argument("--agent-id", default="agent_arch", help="Single agent_id when --all is not set")
    parser.add_argument("--role", default="系统架构师", help="Worker role label")
    parser.add_argument(
        "--capabilities",
        default="answer,review,objection",
        help="Comma-separated capabilities (answer,review,merge,objection)",
    )
    parser.add_argument("--all", action="store_true", help="Start 4 default participants + merger together")
    parser.add_argument("--mock", action="store_true", help="Return mock responses instead of calling LLM API")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding API key")
    parser.add_argument("--interval", type=float, default=0.6, help="Task claim polling interval (s)")
    parser.add_argument("--heartbeat", type=float, default=4.0, help="Heartbeat interval (s)")
    parser.add_argument("--bridge-state", default=os.getenv("BRIDGE_STATE", ""),
                        help="v0.6.0 P2：控制桥共享状态文件（examples/control_bridge.py --state）")
    args = parser.parse_args()

    if not args.mock and not os.getenv(args.api_key_env, ""):
        raise SystemExit(
            f"环境变量 {args.api_key_env} 未设置。请先设置 API Key，或使用 --mock 启动本地测试 Worker。"
        )

    base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

    if args.all:
        specs = [*DEFAULT_PARTICIPANTS, DEFAULT_MERGER]
    else:
        caps = [c.strip() for c in args.capabilities.split(",") if c.strip()]
        specs = [(args.agent_id, args.role, caps)]

    runners: list[ActiveWorkerRunner] = []
    threads: list[threading.Thread] = []
    for aid, role, caps in specs:
        cfg = AgentConfig(
            agent_id=aid,
            role=role,
            model=model,
            base_url=base_url,
            api_key_env=args.api_key_env,
            system_prompt=f"你是{role}，回答精炼、客观、可执行。",
        )
        runner = ActiveWorkerRunner(
            agent=cfg,
            capabilities=caps,
            server_url=args.server,
            use_mock=args.mock,
            poll_interval=args.interval,
            heartbeat_interval=args.heartbeat,
            bridge_state=args.bridge_state or None,
        )
        runners.append(runner)
        t = threading.Thread(target=runner.run, daemon=True)
        t.start()
        threads.append(t)

    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:
        for r in runners:
            r.stop_event.set()
        print("Workers stopped.")


if __name__ == "__main__":
    main()

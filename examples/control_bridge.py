"""Worker 侧常驻控制桥（v0.6.0 P2 示例，纯标准库）。

用途：给「常驻脚本型 worker」一个本地控制入口，让 board 能 pause/resume/offline/reclaim，
并拿到真实状态（当前任务、租约、最近错误、pid）。对话型 agent 没有这个桥，仍只能 pull。

协议：
  GET  /health   -> {ok, agent_id, paused, offline, pid, uptime_sec}
  GET  /status   -> 完整状态（含 current_task/lease_id/last_error/reclaim_seq/...）
  POST /cmd      -> {cmd_id, agent_id, cmd, params}，Header `X-Bridge-Token` 必须匹配
                    回执 {ok, cmd_id, agent_id, cmd, applied_at, state, sig}
                    sig = HMAC-SHA256(token, f"{agent_id}|{cmd_id}|{cmd}|{applied_at}")

状态文件（--state）是桥与 worker 的共享内存：worker 每次循环读取并遵守 paused/offline，
并把 current_task/lease_id/last_error 写回，桥再通过 /status 暴露出去。

启动：
  python examples/control_bridge.py --port 8901 --agent-id workbuddy_main --state ..\\state\\workbuddy.json
worker 侧：
  python agent_worker.py --server http://127.0.0.1:8765 --bridge-state ..\\state\\workbuddy.json
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

COMMANDS = ("pause_claiming", "resume_claiming", "force_heartbeat", "offline", "reclaim", "status")
DEFAULT_TOKEN = os.getenv("BRIDGE_TOKEN", "local-bridge-token")
_STARTED = time.time()
_LOCK = threading.Lock()

STATE: dict[str, Any] = {
    "paused": False,
    "offline": False,
    "reclaim_seq": 0,
    "force_heartbeat_seq": 0,
    "current_task": None,
    "lease_id": None,
    "last_error": None,
    "last_cmd_at": None,
    "updated_at": time.time(),
}


def load_state(path: Path | None) -> None:
    if path and path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                STATE.update({k: data[k] for k in STATE if k in data})
        except Exception as exc:  # 坏文件不致命
            print(f"[bridge] load state failed: {exc}", file=sys.stderr)


def save_state(path: Path | None) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def make_receipt(agent_id: str, cmd_id: str, cmd: str, token: str) -> dict[str, Any]:
    applied_at = time.time()
    raw = f"{agent_id}|{cmd_id}|{cmd}|{applied_at}".encode("utf-8")
    sig = hmac.new(token.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return {
        "ok": True,
        "cmd_id": cmd_id,
        "agent_id": agent_id,
        "cmd": cmd,
        "applied_at": applied_at,
        "state": {k: STATE[k] for k in ("paused", "offline", "reclaim_seq", "force_heartbeat_seq")},
        "sig": sig,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "MultiAgentBoardBridge/0.6.1"
    agent_id = "unknown"
    token = DEFAULT_TOKEN
    state_path: Path | None = None
    runtime_path: Path | None = None
    bridge_version = "0.6.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # 静音默认日志
        pass

    def _send(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            with _LOCK:
                self._send(200, {
                    "ok": True,
                    "version": self.bridge_version,
                    "agent_id": self.agent_id,
                    "paused": STATE["paused"],
                    "offline": STATE["offline"],
                    "pid": os.getpid(),
                    "uptime_sec": round(time.time() - _STARTED, 1),
                })
            return
        if self.path == "/status":
            runtime: dict[str, Any] = {}
            if self.runtime_path and self.runtime_path.exists():
                try:
                    runtime = json.loads(self.runtime_path.read_text(encoding="utf-8"))
                except Exception:
                    runtime = {}
            with _LOCK:
                self._send(200, {
                    "ok": True,
                    "version": self.bridge_version,
                    "agent_id": self.agent_id,
                    "state": dict(STATE),
                    "runtime": runtime,
                })
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/cmd":
            self._send(404, {"ok": False, "error": "not found"})
            return
        if (self.headers.get("X-Bridge-Token") or "") != self.token:
            self._send(403, {"ok": False, "error": "invalid token"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:
            self._send(400, {"ok": False, "error": f"bad json: {exc}"})
            return
        cmd = str(body.get("cmd") or "")
        cmd_id = str(body.get("cmd_id") or "")
        if cmd not in COMMANDS:
            self._send(400, {"ok": False, "error": f"cmd must be one of {list(COMMANDS)}"})
            return
        with _LOCK:
            if cmd == "pause_claiming":
                STATE["paused"] = True
            elif cmd == "resume_claiming":
                STATE["paused"] = False
                STATE["offline"] = False
            elif cmd == "offline":
                STATE["offline"] = True
                STATE["paused"] = True
            elif cmd == "reclaim":
                STATE["reclaim_seq"] = int(STATE.get("reclaim_seq") or 0) + 1
            elif cmd == "force_heartbeat":
                STATE["force_heartbeat_seq"] = int(STATE.get("force_heartbeat_seq") or 0) + 1
            STATE["last_cmd_at"] = time.time()
            STATE["updated_at"] = time.time()
            save_state(self.state_path)
            receipt = make_receipt(self.agent_id, cmd_id, cmd, self.token)
        self._send(200, receipt)


def main() -> int:
    parser = argparse.ArgumentParser(description="Worker 侧常驻控制桥")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--state", default=os.getenv("BRIDGE_STATE", ""))
    parser.add_argument("--runtime", default="", help="worker 运行字段文件（默认 <state>.runtime.json）")
    parser.add_argument("--token", default=DEFAULT_TOKEN)
    args = parser.parse_args()

    state_path = Path(args.state) if args.state else None
    runtime_path = Path(args.runtime) if args.runtime else (
        Path(str(state_path) + ".runtime.json") if state_path else None
    )
    load_state(state_path)
    Handler.agent_id = args.agent_id
    Handler.token = args.token
    Handler.state_path = state_path
    Handler.runtime_path = runtime_path

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[bridge] {args.agent_id} listening on http://{args.host}:{args.port} (state={state_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

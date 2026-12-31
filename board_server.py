"""
Task-Queue + Active-Worker Local Whiteboard Controller (FastAPI).
Listens strictly on 127.0.0.1.

The controller NEVER invokes any LLM or spawns mock fillers.
It handles worker registration, heartbeats, quorum checks, task leases,
blind review isolation, score aggregation, and Markdown archiving to Obsidian.

v0.4.0 任务生命周期（解决 Worker “假在线”）：
  pending（待领取）→ awaiting_ack（已领取，等 ACK）→ running（执行中）→ completed（已提交）
  另有 blocked（重试耗尽仍无响应）/ dropped（降级剔除）。
  注册与心跳只证明“连接在”，不再等于“能接题”；ACK + 执行超时由 supervisor 盯着。

Worker Protocol Endpoints:
  - POST /workers/register   : Register agent_id, role, capabilities
  - POST /workers/heartbeat  : Renew worker heartbeat
  - GET  /workers            : Query online/offline + ready/quarantined worker registry
  - POST /tasks/claim        : Claim an eligible task with lease (status -> awaiting_ack)
  - POST /tasks/ack          : v0.4 ACK 领取（status -> running，进入执行计时）
  - POST /tasks/submit       : Submit task result (awaiting_ack 提交视作隐式 ACK)
  - POST /tasks/renew        : Renew an active lease / ACK 截止时间
  - POST /tasks/release      : P0 actively give back a leased task to the pool (no wait for expiry)

Controller & Web Endpoints:
  - GET  /health             : Service health check (含 blocked/paused/quarantine 计数)
  - POST /runs               : Create a discussion run (with required_agents / min_participants)
  - GET  /runs               : List run summaries (optional ?stage= filter)
  - POST /runs/{run_id}/resume : v0.4 恢复被阻塞暂停的 run
  - GET  /notifications      : v0.4 阻塞通知（网页红点 / 声音 / 桌面通知同源）
  - POST /notifications/{id}/ack : v0.4 标记通知已读
  - GET  /runs/{run_id}      : Query run progress, task leases (lease_expires_at/attempts), final archive
  - GET  /runs/{run_id}/events : P0 append-only run event log (claim/submit/review/stage/release/orphan)
  - GET  /events             : P0 global worker-lifecycle event log (register/offline/launch/stop)
  - GET  /workers/registry   : P3 static worker registry + running/pid/health probe
  - POST /workers/launch     : P3 one-click spawn a registered resident worker
  - POST /workers/stop       : P3 stop a launcher-spawned worker
  - GET  /                   : Minimal web submit page
  - GET  /runs/{run_id}/view : Minimal live progress & result page
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import os
import random
import re
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
import uvicorn

from multi_agent_orchestrator import Aggregator, Anonymizer, Answer, FinalResult, Review

DEFAULT_INBOX_DIR = r"D:\Documents\knowledge\inbox"
INBOX_DIR = Path(os.getenv("OBSIDIAN_INBOX_DIR", DEFAULT_INBOX_DIR))
HOST = "127.0.0.1"
PORT = int(os.getenv("BOARD_PORT", "8765"))
HEARTBEAT_TTL_SEC = float(os.getenv("HEARTBEAT_TTL_SEC", "15.0"))
ORPHAN_AFTER_SEC = float(os.getenv("ORPHAN_AFTER_SEC", "30.0"))
SUPPLEMENT_GAP_THRESHOLD = float(os.getenv("SUPPLEMENT_GAP_THRESHOLD", "0.5"))
SUPPLEMENT_CONF_THRESHOLD = float(os.getenv("SUPPLEMENT_CONF_THRESHOLD", "0.80"))

# v0.4 任务生命周期与监督器（解决“假在线”）
ACK_TIMEOUT_SEC = float(os.getenv("ACK_TIMEOUT_SEC", "30.0"))  # 下发后等 ACK 的秒数
EXEC_TIMEOUT_BY_STAGE = {  # 执行阶段超时按任务复杂度分档（秒）
    "answering": float(os.getenv("EXEC_TIMEOUT_ANSWERING", "900.0")),
    "reviewing": float(os.getenv("EXEC_TIMEOUT_REVIEWING", "600.0")),
    "merging": float(os.getenv("EXEC_TIMEOUT_MERGING", "600.0")),
    "objecting": float(os.getenv("EXEC_TIMEOUT_OBJECTING", "300.0")),
}
MAX_TASK_RETRIES = int(os.getenv("MAX_TASK_RETRIES", "1"))  # 默认只重试 1 次（共 2 次领取机会）
# 连续失败几次隔离：默认 = 重试次数 + 1，保证单 Worker 也能把任务走到 blocked 再被隔离
QUARANTINE_FAIL_THRESHOLD = int(os.getenv("QUARANTINE_FAIL_THRESHOLD", "3"))
QUARANTINE_SEC = float(os.getenv("QUARANTINE_SEC", "300.0"))  # 隔离时长
DESKTOP_NOTIFY = os.getenv("DESKTOP_NOTIFY", "1") != "0"  # 桌面通知开关

# v0.4.4 质量闸门 / 预算 / 通知梯度
MIN_ANSWER_CHARS = int(os.getenv("MIN_ANSWER_CHARS", "10"))  # 作答最短字符数（防空答/敷衍）
QUALITY_REJECT_LIMIT = int(os.getenv("QUALITY_REJECT_LIMIT", "2"))  # 同一任务累计被质量闸门拒几次后走 stall 流程
RUN_MAX_WALL_SEC = float(os.getenv("RUN_MAX_WALL_SEC", "7200"))  # run 级 wall-clock 预算（默认 2 小时，宽松）
RUN_MAX_TOKENS = int(os.getenv("RUN_MAX_TOKENS", "2000000"))  # run 级 token 预算（客户端可选上报）
NOTIFY_COOLDOWN_SEC = float(os.getenv("NOTIFY_COOLDOWN_SEC", "120"))  # 同任务同等级通知冷却

# v0.6.0 P2 worker 控制面
BRIDGE_TOKEN = os.getenv("BRIDGE_TOKEN", "local-bridge-token")  # board 与 worker bridge 的共享令牌
BRIDGE_TIMEOUT_SEC = float(os.getenv("BRIDGE_TIMEOUT_SEC", "5.0"))
BRIDGE_COMMANDS = ("pause_claiming", "resume_claiming", "force_heartbeat", "offline", "reclaim", "status")

# v0.6.1 修复项
BRIDGE_PROBE_SEC = float(os.getenv("BRIDGE_PROBE_SEC", "5.0"))  # bridge health 探测周期
ALLOW_UNSIGNED_RECEIPTS = os.getenv("ALLOW_UNSIGNED_RECEIPTS", "0") != "0"  # 默认强制回执签名
RECEIPT_MAX_AGE_SEC = float(os.getenv("RECEIPT_MAX_AGE_SEC", "300"))  # 回执新鲜度窗口（防重放）
HUMAN_WAIT_TIMEOUT_SEC = float(os.getenv("HUMAN_WAIT_TIMEOUT_SEC", "300"))  # human_in_loop 任务无人接的兜底
COMMAND_CACHE_TTL_SEC = float(os.getenv("COMMAND_CACHE_TTL_SEC", "600"))  # cmd_id 幂等缓存
try:
    BUILD_HASH = hashlib.md5(Path(__file__).read_bytes()).hexdigest()[:12]
except Exception:
    BUILD_HASH = "unknown"

# v0.9.0 运行模式：cdp=网页 GUI 适配器；worker=resident/human_in_loop。落盘以便重启后保持。
MODE_PATH = Path(__file__).parent / ".board_mode"


def _load_mode() -> str:
    try:
        value = MODE_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        return "worker"
    return value if value in ("cdp", "worker") else "worker"


_MODE: Literal["cdp", "worker"] = _load_mode()  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class WorkerInfo:
    agent_id: str
    role: str
    capabilities: list[str]
    status: Literal["online", "offline"] = "online"
    registered_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    # v0.4 执行形态：常驻桥（可无人值守） vs 需人工接管（只能在对话回合里干活）
    execution_mode: Literal["resident_bridge", "human_in_loop"] = "resident_bridge"
    bridge_url: str | None = None
    # v0.4 “假在线”治理：心跳只证明连接在，ACK/提交才证明能干活
    last_ack_at: float | None = None
    last_task_at: float | None = None  # 最近一次成功提交
    fail_streak: int = 0  # 连续 ACK/执行超时次数
    quarantined_until: float | None = None
    last_stall_reason: str | None = None
    last_receipt: dict[str, Any] | None = None  # v0.6.0 P2 最近一次 bridge 回执
    # v0.6.1：把 bridge 的 paused/offline 投影进 ready（避免“假在线”复辟）
    bridge_ready: bool | None = None
    bridge_checked_at: float | None = None
    bridge_version: str | None = None
    # v0.8.0 CDP 等执行适配器上报的细粒度状态（process/cdp/page/phase/ready）
    adapter_state: dict[str, Any] | None = None
    # v0.9.0 方案隔离：cdp=网页 GUI 适配器；worker=resident/human_in_loop
    scheme: Literal["cdp", "worker"] = "worker"


@dataclass
class TaskItem:
    task_id: str
    run_id: str
    stage: Literal["answering", "reviewing", "merging", "objecting"]
    capability: str  # "answer" | "review" | "merge" | "objection"
    preferred_agent_id: str | None = None
    target_answer_id: str | None = None
    excluded_agent_id: str | None = None  # author agent_id (never review own answer)
    # v0.4 生命周期：pending -> awaiting_ack -> running -> completed（或 blocked / dropped）
    status: Literal["pending", "awaiting_ack", "running", "completed", "blocked", "dropped"] = "pending"
    assigned_to: str | None = None
    lease_id: str | None = None
    lease_expires_at: float | None = None
    ack_deadline: float | None = None
    running_since: float | None = None
    attempts: int = 0
    orphaned: bool = False
    pending_since: float = field(default_factory=time.time)
    supplement: bool = False
    blocked_at: float | None = None
    blocked_reason: str | None = None
    quality_rejects: int = 0  # v0.4.4 质量闸门拒绝次数


@dataclass
class ObjectionCheck:
    agent_id: str
    agree: bool
    objections: list[str]
    suggestions: list[str]


@dataclass
class BoardRun:
    run_id: str
    question: str
    required_agents: list[str]
    min_participants: int
    merger_id: str | None
    quorum_timeout_sec: float
    task_lease_sec: float
    rubric: list[str]
    stage: Literal[
        "waiting_quorum",
        "answering",
        "reviewing",
        "merging",
        "objecting",
        "paused",
        "completed",
        "failed",
    ] = "waiting_quorum"
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y%m%d_%H%M%S"))
    quorum_deadline: float = field(default_factory=lambda: time.time() + 30.0)
    participants: list[str] = field(default_factory=list)
    absent_agents: list[str] = field(default_factory=list)
    error: str | None = None
    tasks: list[TaskItem] = field(default_factory=list)
    answers: list[Answer] = field(default_factory=list)
    reviews: list[Review] = field(default_factory=list)
    score_board: dict[str, float] = field(default_factory=dict)
    top2_answer_ids: list[str] = field(default_factory=list)
    final: FinalResult | None = None
    objections: list[ObjectionCheck] = field(default_factory=list)
    output_path: str | None = None
    supplement_done: bool = False
    supplement_answer_ids: list[str] = field(default_factory=list)
    # v0.4.3 分级准入：true 时拒绝 human_in_loop 成员
    require_unattended: bool = False
    # v0.4.4 预算与 kill switch
    max_wall_sec: float = 0.0  # 0 表示用环境变量默认
    max_tokens: int = 0  # 0 表示用环境变量默认
    tokens_used: int = 0
    killed: bool = False
    budget_paused: bool = False
    started_at: float = field(default_factory=time.time)
    # v0.4 阻塞/降级留痕
    paused_reason: str | None = None
    paused_stage: str | None = None
    paused_at: float | None = None
    degraded_agents: list[str] = field(default_factory=list)
    # P0: append-only 事件流水（只追加不修改），SSE/遥测/审计的共同数据源
    events: list[dict[str, Any]] = field(default_factory=list)
    # P0: submit 幂等键 → 首次响应缓存；按 (task_id, agent_id, key) 隔离，避免同 run 不同任务串回放
    idempotency: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    # v0.9.0 创建时的运行模式快照：切换模式不影响进行中的 run
    mode: Literal["cdp", "worker"] = "worker"


class RegisterWorkerRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    role: str = Field(..., min_length=1)
    capabilities: list[str] = Field(default_factory=lambda: ["answer", "review", "objection"])
    # v0.4 执行形态：resident_bridge=可无人值守；human_in_loop=只能人工接管（超时立刻通知）
    execution_mode: Literal["resident_bridge", "human_in_loop"] | None = None
    # v0.9.0 方案隔离：cdp=网页 GUI；worker=resident/human
    scheme: Literal["cdp", "worker"] | None = None
    bridge_url: str | None = None


class HeartbeatRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)


class ClaimTaskRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    run_id: str | None = None
    # v0.4 长轮询：最多阻塞 wait_sec 秒等任务（常驻桥用长轮询替代 1s 短轮询）
    wait_sec: float = Field(default=0.0, ge=0, le=60)


class SetModeRequest(BaseModel):
    execution_mode: Literal["resident_bridge", "human_in_loop"]
    bridge_url: str | None = None


class KillRunRequest(BaseModel):
    reason: str = "operator kill switch"


class WorkerCommandRequest(BaseModel):
    """v0.6.0 P2：向 worker 的本地 bridge 下发控制指令。"""
    cmd: str = Field(..., min_length=1)
    cmd_id: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class WorkerStateRequest(BaseModel):
    """v0.8.0：执行适配器上报细粒度状态（process/cdp/page/phase/ready）。"""
    state: dict[str, Any] = Field(default_factory=dict)


class SubmitTaskRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    task_id: str = Field(..., min_length=1)
    lease_id: str = Field(..., min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    # P0: 幂等键（小票号）。同 key 重复提交回放首次结果，网络抖动可安全重试
    idempotency_key: str | None = None


class RenewTaskRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    task_id: str = Field(..., min_length=1)
    lease_id: str = Field(..., min_length=1)
    extend_sec: float | None = Field(default=None, gt=0)


class AckTaskRequest(BaseModel):
    """v0.4 领取确认：claim 只代表“拿到题”，ACK 才代表“开始干”。"""
    agent_id: str = Field(..., min_length=1)
    task_id: str = Field(..., min_length=1)
    lease_id: str = Field(..., min_length=1)


class ReleaseTaskRequest(BaseModel):
    """P0: 主动还书。worker 放弃已领任务，立即回池，不必等租约到期。"""
    agent_id: str = Field(..., min_length=1)
    task_id: str = Field(..., min_length=1)
    lease_id: str = Field(..., min_length=1)


class LaunchWorkerRequest(BaseModel):
    """P3: 按静态注册表一键拉起常驻 worker。"""
    agent_id: str = Field(..., min_length=1)


class StopWorkerRequest(BaseModel):
    """P3: 停止由 launcher 拉起的 worker。"""
    agent_id: str = Field(..., min_length=1)


class CreateRunRequest(BaseModel):
    question: str = Field(..., min_length=1)
    required_agents: list[str] = Field(default_factory=list)
    min_participants: int = Field(default=3, ge=2, le=10)
    merger_id: str | None = "merger"
    quorum_timeout_sec: float = Field(default=30.0, gt=0)
    # v0.6.1 deprecated：租约改由 ACK_TIMEOUT_SEC + EXEC_TIMEOUT_* 决定，此字段仅为兼容保留、不再生效
    task_lease_sec: float = Field(default=60.0, gt=0)
    rubric: list[str] = Field(default_factory=lambda: ["正确性", "完整性", "可执行性"])
    # v0.4.3 分级准入：为 true 时拒绝 human_in_loop 成员（要求真正无人值守）
    require_unattended: bool = False
    # v0.4.4 预算（None=用环境变量默认）
    max_wall_sec: float | None = None
    max_tokens: int | None = None


# ---------------------------------------------------------------------------
# FastAPI App & Shared State
# ---------------------------------------------------------------------------

_app_kwargs: dict[str, Any] = {"title": "Multi-Agent Task-Queue Controller", "version": "0.9.0"}
if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
    _app_kwargs["telemetry"] = {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
    }

app = FastAPI(**_app_kwargs)
# v0.6.1：改 RLock —— _record_command 需要在持有 _LOCK 的校验分支里写审计（Lock 会自锁）
_LOCK = threading.RLock()
_WORKERS: dict[str, WorkerInfo] = {}
_RUNS: dict[str, BoardRun] = {}

# P0: 全局 worker 生命周期事件（append-only）
_GLOBAL_EVENTS: list[dict[str, Any]] = []
# P3: launcher 拉起的进程表 agent_id -> Popen
_LAUNCHED: dict[str, subprocess.Popen] = {}
# v0.4 阻塞通知队列（网页红点 / 声音 / 桌面通知同源，只追加）
_NOTIFICATIONS: list[dict[str, Any]] = []
# v0.6.0 P2 控制面审计（只追加）
_COMMAND_AUDIT: list[dict[str, Any]] = []
# v0.6.1 cmd_id 幂等缓存（防重复点击/网络重试重复执行）
_COMMAND_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
# P3: 静态 worker 注册表文件
REGISTRY_PATH = Path(os.getenv("WORKER_REGISTRY", str(Path(__file__).parent / "workers_registry.json")))


def _ev(run: BoardRun, kind: str, **kw: Any) -> None:
    """P0: 向 run 追加一条只增不改的事件。"""
    run.events.append({"ts": time.time(), "kind": kind, **kw})


def _gev(kind: str, **kw: Any) -> None:
    """P0: 向全局追加一条 worker 生命周期事件。"""
    _GLOBAL_EVENTS.append({"ts": time.time(), "kind": kind, **kw})


def _load_registry() -> list[dict[str, Any]]:
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else data.get("workers", [])
    except Exception:
        return []


def _pid_alive(pid: int) -> bool:
    """P3: 只读探测进程是否存活（Windows OpenProcess+GetExitCodeProcess，不杀进程）。"""
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = wintypes.DWORD()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    except Exception:
        return False


# ---------------------------------------------------------------------------
# v0.4 可用性 / 监督器 / 通知
# ---------------------------------------------------------------------------

def _exec_timeout(stage: str) -> float:
    return EXEC_TIMEOUT_BY_STAGE.get(stage, 600.0)


def _find_task(task_id: str) -> tuple[BoardRun | None, TaskItem | None]:
    for run in _RUNS.values():
        for t in run.tasks:
            if t.task_id == task_id:
                return run, t
    return None, None


def _worker_available(w: WorkerInfo | None, now: float | None = None, for_dispatch: bool = True) -> bool:
    """心跳只证明连接在。

    - for_dispatch=True：还要在线、未被隔离、bridge 未声明 paused/offline、适配器未声明 ready=False；
    - for_dispatch=False：只看“活着”，用于监督器判断已有任务是否该回收。
      CDP 适配器在执行期会上报 ready=False（busy），这不等于它掉线，不能把正在跑的任务判成 stall。
    """
    ts = now if now is not None else time.time()
    if w is None or w.status != "online":
        return False
    if w.quarantined_until is not None:
        if ts < w.quarantined_until:
            return False
        # 隔离已到期：清掉过期时间戳，避免 /workers 与页面继续把可用 Worker 显示成“隔离中”。
        # fail_streak 保留，仍由成功提交清零，防止再次失败时重新获得完整隔离宽限。
        w.quarantined_until = None
    if w.bridge_ready is False:
        return False
    if for_dispatch and w.adapter_state is not None and w.adapter_state.get("ready") is False:
        return False
    return True


def _quarantine(worker: WorkerInfo, now: float, reason: str) -> None:
    worker.quarantined_until = now + QUARANTINE_SEC
    worker.last_stall_reason = reason
    _gev(
        "worker_quarantined",
        agent=worker.agent_id,
        until=worker.quarantined_until,
        reason=reason,
        fail_streak=worker.fail_streak,
    )


def _desktop_notify(title: str, message: str) -> str:
    """v0.4 桌面通知 + 系统提示音（best-effort，失败不影响主流程）。"""
    if not DESKTOP_NOTIFY:
        return "disabled"
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONHAND)
    except Exception:
        pass
    ps = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$texts = $tpl.GetElementsByTagName('text')
$texts.Item(0).AppendChild($tpl.CreateTextNode($env:MAB_NOTIFY_TITLE)) | Out-Null
$texts.Item(1).AppendChild($tpl.CreateTextNode($env:MAB_NOTIFY_BODY)) | Out-Null
$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('MultiAgentBoard').Show($toast)
"""
    try:
        env = dict(os.environ)
        env["MAB_NOTIFY_TITLE"] = title
        env["MAB_NOTIFY_BODY"] = message
        encoded = base64.b64encode(ps.encode("utf-16-le")).decode()
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            env=env,
            timeout=8,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return "toast"
    except Exception:
        return "beep-only"


def _notify_blocked(
    run: BoardRun, task: TaskItem, agent: str, retries: int, reason: str, needs_human: bool = False
) -> dict[str, Any]:
    """v0.4 阻塞通知：网页红点/声音/桌面通知同源，明确写清谁、卡哪步、重试几次。

    v0.4.3 去重：同一任务 + 同一原因只保留一条未读。
    v0.4.4 梯度：level 1 重试 / 2 阻塞 / 3 需人工；同等级在 NOTIFY_COOLDOWN_SEC 内不重复打扰，
    等级升高（重试→阻塞→人工）立即再报。
    """
    level = 1 if (not needs_human and retries < MAX_TASK_RETRIES) else (2 if not needs_human else 3)
    last = None
    for old in _NOTIFICATIONS:
        if old.get("task_id") == task.task_id and old.get("run_id") == run.run_id:
            last = old
    if last is not None and not last.get("acked"):
        same_reason = last.get("reason") == reason and bool(last.get("needs_human")) == needs_human
        same_or_lower_level = level <= int(last.get("level", 0) or 0)
        if same_reason or (same_or_lower_level and time.time() - float(last.get("ts", 0)) < NOTIFY_COOLDOWN_SEC):
            return last
    if needs_human:
        message = f"{agent} 需人工接管：卡在 {task.stage}（{reason}），已停止自动重排"
    else:
        message = f"{agent} 卡在 {task.stage}（已重试 {retries} 次，原因 {reason}）"
    rec: dict[str, Any] = {
        "id": uuid.uuid4().hex[:8],
        "ts": time.time(),
        "kind": "blocked",
        "level": level,
        "run_id": run.run_id,
        "task_id": task.task_id,
        "agent_id": agent,
        "stage": task.stage,
        "retries": retries,
        "reason": reason,
        "needs_human": needs_human,
        "action": "takeover" if needs_human else "retry_exhausted",
        "message": message,
        "acked": False,
        "auto_acked": False,
        "desktop": None,
    }
    _NOTIFICATIONS.append(rec)
    _ev(run, "blocked_notified", task=task.task_id, agent=agent, stage=task.stage, retries=retries, reason=reason)
    if DESKTOP_NOTIFY:
        def _bg() -> None:
            try:
                rec["desktop"] = _desktop_notify("MultiAgentBoard 阻塞", rec["message"])
            except Exception:
                rec["desktop"] = "failed"

        threading.Thread(target=_bg, daemon=True).start()
    return rec


def _ack_task_notifications(task_id: str, why: str = "task_done") -> int:
    """v0.4.3 任务完成/释放/剔除后，把该任务的未读通知自动消解，避免通知风暴。"""
    n = 0
    for rec in _NOTIFICATIONS:
        if rec.get("task_id") == task_id and not rec.get("acked"):
            rec["acked"] = True
            rec["auto_acked"] = True
            rec["acked_reason"] = why
            n += 1
    return n


def _ack_run_notifications(run_id: str, why: str = "run_closed") -> int:
    n = 0
    for rec in _NOTIFICATIONS:
        if rec.get("run_id") == run_id and not rec.get("acked"):
            rec["acked"] = True
            rec["auto_acked"] = True
            rec["acked_reason"] = why
            n += 1
    return n


def _notify_budget(run: BoardRun, detail: str) -> dict[str, Any]:
    """v0.4.4 预算超限通知（同 run 只报一条未读）。"""
    for old in _NOTIFICATIONS:
        if old.get("run_id") == run.run_id and old.get("kind") == "budget" and not old.get("acked"):
            return old
    rec: dict[str, Any] = {
        "id": uuid.uuid4().hex[:8],
        "ts": time.time(),
        "kind": "budget",
        "level": 3,
        "run_id": run.run_id,
        "task_id": None,
        "agent_id": None,
        "stage": run.stage,
        "retries": 0,
        "reason": "budget_exceeded",
        "needs_human": True,
        "action": "takeover",
        "message": f"run {run.run_id} {detail}，已自动暂停（预算/kill switch）",
        "acked": False,
        "auto_acked": False,
        "desktop": None,
    }
    _NOTIFICATIONS.append(rec)
    _ev(run, "budget_notified", detail=detail)
    if DESKTOP_NOTIFY:
        def _bg() -> None:
            try:
                rec["desktop"] = _desktop_notify("MultiAgentBoard 预算", rec["message"])
            except Exception:
                rec["desktop"] = "failed"

        threading.Thread(target=_bg, daemon=True).start()
    return rec


def _pause_run(run: BoardRun, reason: str, now: float) -> None:
    if run.stage in ("paused", "completed", "failed"):
        return
    run.paused_stage = run.stage
    run.stage = "paused"
    run.paused_reason = reason
    run.paused_at = now
    _ev(run, "run_paused", reason=reason, paused_stage=run.paused_stage)


def _drop_agent(run: BoardRun, agent: str, now: float) -> int:
    """v0.4 降级：把不可用成员从本 run 剔除，未完成任务标 dropped，不再阻塞阶段推进。"""
    if agent not in run.degraded_agents:
        run.degraded_agents.append(agent)
    run.participants = [a for a in run.participants if a != agent]
    dropped = 0
    for t in run.tasks:
        if t.status == "completed":
            continue
        if t.assigned_to == agent or t.preferred_agent_id == agent:
            t.status = "dropped"
            t.blocked_reason = "agent_blocked"
            t.assigned_to = None
            t.lease_id = None
            t.lease_expires_at = None
            t.ack_deadline = None
            t.running_since = None
            dropped += 1
    _ev(run, "agent_dropped", agent=agent, dropped_tasks=dropped)
    return dropped


def _apply_blocked_policy(run: BoardRun, task: TaskItem, agent: str | None, now: float) -> None:
    """必到成员 → 暂停；非必到成员 → 达到最低人数后降级继续，否则暂停。"""
    if not agent or agent in run.degraded_agents:
        return
    required = agent in run.required_agents or agent == run.merger_id
    retries = max(0, task.attempts - 1)
    if required:
        _pause_run(run, f"必到成员 {agent} 卡在 {task.stage}（已重试 {retries} 次，{task.blocked_reason}）", now)
        return
    remaining = [a for a in run.participants if a != agent and _worker_available(_WORKERS.get(a), now, for_dispatch=False)]
    _drop_agent(run, agent, now)
    if len(remaining) >= run.min_participants:
        _ev(run, "degraded_continue", agent=agent, remaining=remaining, min=run.min_participants)
        _advance_stage_if_ready(run)
    else:
        _pause_run(
            run,
            f"非必到成员 {agent} 卡在 {task.stage}，剩余 {len(remaining)} 人 < 最低 {run.min_participants} 人",
            now,
        )


def _block_exhausted(run: BoardRun, task: TaskItem, now: float, reason: str) -> None:
    """领取次数用尽：不再回池，直接 blocked + 告警（防止 release 风暴无限重领）。"""
    agent = task.preferred_agent_id or task.assigned_to
    task.status = "blocked"
    task.blocked_at = now
    task.blocked_reason = reason
    task.assigned_to = None
    task.lease_id = None
    task.lease_expires_at = None
    task.ack_deadline = None
    task.running_since = None
    _ev(run, "task_blocked", task=task.task_id, agent=agent, stage=task.stage,
        reason=reason, retries=MAX_TASK_RETRIES, needs_human=False)
    _notify_blocked(run, task, agent or "unknown", MAX_TASK_RETRIES, reason, needs_human=False)
    _apply_blocked_policy(run, task, agent, now)


def _handle_stall(run: BoardRun, task: TaskItem, now: float, reason: str) -> None:
    """ACK/执行超时统一处理：记失败 → 重试（≤MAX_TASK_RETRIES）→ 阻塞 + 通知 + 策略。"""
    agent = task.assigned_to
    w = _WORKERS.get(agent or "")
    # 「需人工接管」型 Agent：不重试、不隔离，超时立刻通知人来接
    needs_human = bool(w is not None and w.execution_mode == "human_in_loop")
    if w is not None:
        w.fail_streak += 1
        w.last_stall_reason = reason
        if not needs_human and w.fail_streak >= QUARANTINE_FAIL_THRESHOLD:
            _quarantine(w, now, reason)
    _ev(run, "task_stalled", task=task.task_id, agent=agent, stage=task.stage, reason=reason, attempts=task.attempts)

    retries_allowed = 0 if needs_human else MAX_TASK_RETRIES
    if task.attempts <= retries_allowed:
        task.status = "pending"
        task.assigned_to = None
        task.lease_id = None
        task.lease_expires_at = None
        task.ack_deadline = None
        task.running_since = None
        task.orphaned = True
        task.pending_since = now
        _ev(run, "retry_scheduled", task=task.task_id, agent=agent, retry=task.attempts, reason=reason)
        return

    task.status = "blocked"
    task.blocked_at = now
    task.blocked_reason = "needs_human" if needs_human else reason
    task.assigned_to = None
    task.lease_id = None
    task.lease_expires_at = None
    task.ack_deadline = None
    task.running_since = None
    _ev(run, "task_blocked", task=task.task_id, agent=agent, stage=task.stage,
        reason=task.blocked_reason, retries=max(0, task.attempts - 1), needs_human=needs_human)
    _notify_blocked(run, task, agent or "unknown", max(0, task.attempts - 1), task.blocked_reason, needs_human=needs_human)
    _apply_blocked_policy(run, task, agent, now)


def _supervise(now: float) -> None:
    """v0.4 监督器：ACK 超时 / 执行超时 / 掉线 / 被隔离，一律进入统一 stall 处理。"""
    for run in _RUNS.values():
        if run.stage in ("waiting_quorum", "paused", "completed", "failed"):
            continue
        # v0.4.4 预算：wall-clock / token 超限自动暂停 + 告警（默认很宽松）
        wall_limit = run.max_wall_sec or RUN_MAX_WALL_SEC
        token_limit = run.max_tokens or RUN_MAX_TOKENS
        if now - run.started_at > wall_limit:
            _pause_run(run, f"预算超限：wall-clock {now - run.started_at:.0f}s > {wall_limit:.0f}s", now)
            run.budget_paused = True
            _notify_budget(run, f"wall-clock 超预算（{now - run.started_at:.0f}s > {wall_limit:.0f}s）")
            continue
        if run.tokens_used > token_limit:
            _pause_run(run, f"预算超限：tokens {run.tokens_used} > {token_limit}", now)
            run.budget_paused = True
            _notify_budget(run, f"token 超预算（{run.tokens_used} > {token_limit}）")
            continue
        for task in run.tasks:
            if task.status not in ("awaiting_ack", "running"):
                continue
            w = _WORKERS.get(task.assigned_to or "")
            unavailable = not _worker_available(w, now, for_dispatch=False)
            if task.status == "awaiting_ack":
                if unavailable or (task.ack_deadline is not None and now >= task.ack_deadline):
                    _handle_stall(run, task, now, "offline" if unavailable else "ack_timeout")
            else:  # running
                if unavailable or (task.lease_expires_at is not None and now >= task.lease_expires_at):
                    _handle_stall(run, task, now, "offline" if unavailable else "exec_timeout")


# ---------------------------------------------------------------------------
# Internal Helpers (State Machine, Quorum, Leases, Archiver)
# ---------------------------------------------------------------------------

def _write_markdown_archive(run: BoardRun) -> Path:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{run.created_at}-{run.run_id}.md"
    target = INBOX_DIR / filename

    lines: list[str] = [
        "---",
        f"run_id: {run.run_id}",
        f"created_at: {run.created_at}",
        f"participants: [{', '.join(run.participants)}]",
        f"merger: {run.merger_id}",
        "tags: [multi-agent, inbox]",
        "---",
        "",
        f"# {run.question}",
        "",
        "## 1. 终审成稿",
        "",
        run.final.final_answer if run.final else "",
        "",
        f"- **置信度**: {run.final.confidence if run.final else 'N/A'}",
        f"- **Top2 匿名编号**: {', '.join(run.top2_answer_ids)}",
        f"- **未决问题**: {', '.join(run.final.unresolved) if (run.final and run.final.unresolved) else '无'}",
        "",
        "## 2. 异议检查（非 Merger 参与 Agent）",
        "",
    ]
    for obj in run.objections:
        status = "同意" if obj.agree else "有异议"
        lines.append(f"### `{obj.agent_id}`（{status}）")
        if obj.objections:
            lines.append("- **异议点**：" + "；".join(obj.objections))
        if obj.suggestions:
            lines.append("- **补充建议**：" + "；".join(obj.suggestions))
        if not obj.objections and not obj.suggestions:
            lines.append("- 无额外异议。")
        lines.append("")

    lines.extend(["## 3. 汇总得分榜", ""])
    for aid, score in run.score_board.items():
        lines.append(f"- **答案 {aid}**: `{score}`")
    lines.append("")

    lines.extend(["## 4. 各 Agent 独立作答（匿名映射）", ""])
    for ans in run.answers:
        lines.append(f"### 答案 {ans.answer_id}（作者：`{ans.agent_id}`）")
        lines.append("")
        lines.append(ans.content)
        lines.append("")

    lines.extend(["## 5. 交叉盲评明细", ""])
    for rev in run.reviews:
        lines.append(
            f"- **`{rev.reviewer_agent_id}` -> 答案 `{rev.answer_id}`** | "
            f"评分: {json.dumps(rev.scores, ensure_ascii=False)} | 排名: {rev.rank}"
        )
        if rev.weaknesses:
            lines.append(f"  - 不足: {'；'.join(rev.weaknesses)}")
        if rev.suggestions:
            lines.append(f"  - 建议: {'；'.join(rev.suggestions)}")
    lines.append("")

    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def _evaluate_quorum(run: BoardRun, now: float) -> None:
    if run.stage != "waiting_quorum":
        return

    online_workers = {
        wid: w for wid, w in _WORKERS.items()
        if _worker_available(w, now) and w.scheme == run.mode
    }
    absent: list[str] = []

    # 1. Check required answer agents
    selected_participants: list[str] = []
    for req_id in run.required_agents:
        w = online_workers.get(req_id)
        if not w or "answer" not in w.capabilities:
            absent.append(req_id)
        elif req_id not in selected_participants:
            selected_participants.append(req_id)

    # 2. Check merger availability
    chosen_merger: str | None = None
    if run.merger_id:
        mw = online_workers.get(run.merger_id)
        if not mw or "merge" not in mw.capabilities:
            if run.merger_id not in absent:
                absent.append(run.merger_id)
        else:
            chosen_merger = run.merger_id
    else:
        for wid, w in online_workers.items():
            if "merge" in w.capabilities and wid not in selected_participants:
                chosen_merger = wid
                break
        if not chosen_merger:
            absent.append("[任意具备 merge 能力的在线 Agent]")

    # 3. Fill up to min_participants from online answer-capable workers (excluding merger)
    for wid, w in online_workers.items():
        if len(selected_participants) >= run.min_participants:
            break
        if wid == chosen_merger or wid in selected_participants:
            continue
        if "answer" in w.capabilities:
            selected_participants.append(wid)

    if not absent and chosen_merger and len(selected_participants) >= run.min_participants:
        # v0.4.3 分级准入：要求无人值守时，human_in_loop 成员直接拒绝并点名
        if run.require_unattended:
            bad = [
                aid
                for aid in list(dict.fromkeys(selected_participants + [chosen_merger]))
                if aid in online_workers and online_workers[aid].execution_mode == "human_in_loop"
            ]
            if bad:
                run.stage = "failed"
                run.absent_agents = bad
                run.error = (
                    f"require_unattended=true，但以下成员是 human_in_loop：{bad}；"
                    "请改用常驻桥/API 入口的 worker，或去掉该参数"
                )
                _ev(run, "unattended_rejected", agents=bad)
                return
        run.participants = selected_participants
        run.merger_id = chosen_merger
        run.absent_agents = []
        run.tasks = [
            TaskItem(
                task_id=uuid.uuid4().hex[:10],
                run_id=run.run_id,
                stage="answering",
                capability="answer",
                preferred_agent_id=pid,
            )
            for pid in run.participants
        ]
        run.stage = "answering"
        _ev(run, "quorum_met", participants=run.participants, merger=run.merger_id)
        return

    if now >= run.quorum_deadline:
        if len(selected_participants) < run.min_participants:
            absent.append(f"在线答题人数不足({len(selected_participants)}/{run.min_participants})")
        run.absent_agents = absent
        run.stage = "failed"
        _ev(run, "quorum_failed", absent=absent)
        run.error = (
            f"集结超时（{run.quorum_timeout_sec}s）：缺席/未就绪项 {absent}，已终止（绝不使用 mock 补位）"
        )


def _sweep_expired(now: float | None = None) -> None:
    ts = now if now is not None else time.time()

    # 1. Mark workers offline if heartbeat expired
    for worker in _WORKERS.values():
        if worker.status == "online" and (ts - worker.last_heartbeat) > HEARTBEAT_TTL_SEC:
            worker.status = "offline"
            _gev("worker_offline", agent=worker.agent_id)

    # 2. v0.4 监督器：ACK 超时 / 执行超时 / 掉线 / 隔离 → 重试或阻塞
    _supervise(ts)

    # 3. 释放/孤儿化：pending 优先任务超时未领取即孤儿化（任何有能力的 Worker 可接）
    for run in _RUNS.values():
        if run.stage == "waiting_quorum":
            _evaluate_quorum(run, ts)
            continue
        if run.stage in ("completed", "failed", "paused"):
            continue

        for task in run.tasks:
            if task.status == "pending" and task.preferred_agent_id and not task.orphaned:
                pref = _WORKERS.get(task.preferred_agent_id)
                stale_unclaimed = (ts - task.pending_since) > ORPHAN_AFTER_SEC
                if pref is None or not _worker_available(pref, ts, for_dispatch=False) or stale_unclaimed:
                    task.orphaned = True
                    _ev(run, "orphaned", task=task.task_id, preferred=task.preferred_agent_id)
                    # 「需人工接管」型 Agent 的任务长时间没人领 → 立刻通知人，而不是干等
                    if pref is not None and pref.execution_mode == "human_in_loop":
                        if not any(n.get("task_id") == task.task_id and n.get("needs_human") for n in _NOTIFICATIONS):
                            _notify_blocked(run, task, pref.agent_id, 0, "unclaimed_needs_human", needs_human=True)
                        # v0.6.1 兜底：等人超过 HUMAN_WAIT_TIMEOUT_SEC 仍无人接 → 自动暂停，不再干等
                        if run.stage != "paused" and (ts - task.pending_since) > HUMAN_WAIT_TIMEOUT_SEC:
                            _pause_run(
                                run,
                                f"human_in_loop 成员 {pref.agent_id} 超过 {HUMAN_WAIT_TIMEOUT_SEC:.0f}s 未领取（stage={task.stage}）",
                                ts,
                            )


def _reaper_loop() -> None:
    while True:
        time.sleep(1.0)
        with _LOCK:
            _sweep_expired()


threading.Thread(target=_reaper_loop, daemon=True).start()


def _bridge_probe_loop() -> None:
    """v0.6.1：定期探测有 bridge_url 的 worker，把 paused/offline 投影进 ready。

    探测失败（超时/拒绝）保持上次值，避免网络抖动把整池标红；只有明确 health 说
    paused/offline 才置 bridge_ready=False。
    """
    while True:
        time.sleep(BRIDGE_PROBE_SEC)
        with _LOCK:
            targets = [(w.agent_id, w.bridge_url) for w in _WORKERS.values() if w.bridge_url]
        for aid, url in targets:
            ready: bool | None = None
            version: str | None = None
            probe_ok = False
            try:
                with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=2) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                ready = not (bool(data.get("paused")) or bool(data.get("offline")))
                version = data.get("version") or data.get("bridge_version")
                probe_ok = True
            except Exception:
                probe_ok = False
            with _LOCK:
                worker = _WORKERS.get(aid)
                if worker is None:
                    continue
                if probe_ok:
                    changed = worker.bridge_ready != ready
                    worker.bridge_ready = ready
                    if changed:
                        _gev("worker_bridge_health", agent=aid, ready=ready)
                # 探测失败保留上次投影（尤其不能把已确认的 paused/offline=False 抹成 None）。
                worker.bridge_checked_at = time.time()
                if version:
                    worker.bridge_version = str(version)


threading.Thread(target=_bridge_probe_loop, daemon=True).start()


def _is_worker_eligible(run: BoardRun, task: TaskItem, worker: WorkerInfo) -> bool:
    if worker.scheme != run.mode:
        return False
    if task.status != "pending" or task.stage != run.stage:
        return False
    # v0.4：被隔离（连续失败）的 Worker 不再参与派活，避免拖住整轮
    if not _worker_available(worker):
        return False
    if task.capability not in worker.capabilities:
        return False

    # If still bound to an online preferred worker, keep affinity
    if task.preferred_agent_id and not task.orphaned and task.preferred_agent_id != worker.agent_id:
        return False

    if task.stage == "answering":
        if task.supplement:
            already_answered = any(
                a.agent_id == worker.agent_id and a.answer_id in run.supplement_answer_ids
                for a in run.answers
            )
        else:
            already_answered = any(a.agent_id == worker.agent_id for a in run.answers)
        already_leased = any(
            t.stage == "answering" and t.status in ("awaiting_ack", "running") and t.assigned_to == worker.agent_id
            for t in run.tasks
        )
        return not already_answered and not already_leased

    if task.stage == "reviewing":
        if worker.agent_id == task.excluded_agent_id:
            return False  # Strictly ban self-review
        already_reviewed = any(
            r.reviewer_agent_id == worker.agent_id and r.answer_id == task.target_answer_id
            for r in run.reviews
        )
        already_leased = any(
            t.stage == "reviewing"
            and t.status in ("awaiting_ack", "running")
            and t.assigned_to == worker.agent_id
            and t.target_answer_id == task.target_answer_id
            for t in run.tasks
        )
        return not already_reviewed and not already_leased

    if task.stage == "merging":
        return True

    if task.stage == "objecting":
        already_checked = any(o.agent_id == worker.agent_id for o in run.objections)
        already_leased = any(
            t.stage == "objecting" and t.status in ("awaiting_ack", "running") and t.assigned_to == worker.agent_id
            for t in run.tasks
        )
        return not already_checked and not already_leased

    return False


def _build_task_payload(run: BoardRun, task: TaskItem) -> dict[str, Any]:
    if task.stage == "answering":
        question = run.question
        if task.supplement and run.final and run.final.unresolved:
            question += "\n\n请针对以下未决争议点补充作答：\n- " + "\n- ".join(run.final.unresolved)
        return {"question": question, "rubric": run.rubric}

    if task.stage == "reviewing":
        target_ans = next(a for a in run.answers if a.answer_id == task.target_answer_id)
        # Strictly omit agent_id / author identity in blind review payload
        return {
            "answer_id": target_ans.answer_id,
            "content": target_ans.content,
            "rubric": run.rubric,
        }

    if task.stage == "merging":
        ans_map = {a.answer_id: a.content for a in run.answers}
        return {
            "question": run.question,
            "top2": {aid: ans_map[aid] for aid in run.top2_answer_ids if aid in ans_map},
            "score_board": run.score_board,
            "feedback": [
                {
                    "answer_id": r.answer_id,
                    "weaknesses": r.weaknesses,
                    "suggestions": r.suggestions,
                }
                for r in run.reviews
            ],
        }

    # stage == "objecting"
    return {
        "question": run.question,
        "final_answer": run.final.final_answer if run.final else "",
        "unresolved": run.final.unresolved if run.final else [],
        "confidence": run.final.confidence if run.final else 0.0,
    }


def _advance_stage_if_ready(run: BoardRun) -> None:
    stage_tasks = [t for t in run.tasks if t.stage == run.stage]
    # v0.4：dropped（降级剔除）不再阻塞阶段推进；但整阶段零完成视为不可继续
    if not stage_tasks or any(t.status not in ("completed", "dropped") for t in stage_tasks):
        return
    if not any(t.status == "completed" for t in stage_tasks):
        _pause_run(run, f"{run.stage} 阶段无任何完成的任务（全员阻塞/降级）", time.time())
        return

    if run.stage == "answering":
        review_tasks: list[TaskItem] = []
        authors = [
            aid for aid in dict.fromkeys(a.agent_id for a in run.answers)
            if aid not in run.degraded_agents
        ]
        if run.supplement_done:
            # 补轮：只匿名化新增答案，编号接续原有字母，原有编号保持稳定
            new_answers = [a for a in run.answers if a.answer_id in run.supplement_answer_ids]
            random.shuffle(new_answers)
            base = len(run.answers) - len(new_answers)
            for i, ans in enumerate(new_answers):
                ans.answer_id = string.ascii_uppercase[base + i] if base + i < 26 else f"S{base + i}"
            run.supplement_answer_ids = [a.answer_id for a in new_answers]
            target_answers = new_answers
        else:
            run.answers = Anonymizer.anonymize(run.answers)
            target_answers = run.answers
        for ans in target_answers:
            for reviewer_id in authors:
                if reviewer_id == ans.agent_id:
                    continue
                review_tasks.append(
                    TaskItem(
                        task_id=uuid.uuid4().hex[:10],
                        run_id=run.run_id,
                        stage="reviewing",
                        capability="review",
                        preferred_agent_id=reviewer_id,
                        target_answer_id=ans.answer_id,
                        excluded_agent_id=ans.agent_id,
                    )
                )
        run.tasks.extend(review_tasks)
        run.stage = "reviewing"
        _ev(run, "stage", frm="answering", to="reviewing")

    elif run.stage == "reviewing":
        ranked = Aggregator.aggregate(run.answers, run.reviews, run.rubric)
        run.score_board = dict(ranked)
        run.top2_answer_ids = [aid for aid, _ in ranked[:2]]
        run.tasks.append(
            TaskItem(
                task_id=uuid.uuid4().hex[:10],
                run_id=run.run_id,
                stage="merging",
                capability="merge",
                preferred_agent_id=run.merger_id,
            )
        )
        run.stage = "merging"
        _ev(run, "stage", frm="reviewing", to="merging", score_board=run.score_board)

    elif run.stage == "merging":
        ranked = sorted(run.score_board.items(), key=lambda kv: kv[1], reverse=True)
        gap = (ranked[0][1] - ranked[1][1]) if len(ranked) >= 2 else 0.0
        conf = run.final.confidence if run.final else 0.0
        if (gap < SUPPLEMENT_GAP_THRESHOLD or conf < SUPPLEMENT_CONF_THRESHOLD) and not run.supplement_done:
            # 条件补轮（初版最多1轮）：复用原答题 agent 围绕 unresolved 补答→盲评→重新合并
            run.supplement_done = True
            authors = list(dict.fromkeys(a.agent_id for a in run.answers))
            run.tasks.extend(
                TaskItem(
                    task_id=uuid.uuid4().hex[:10],
                    run_id=run.run_id,
                    stage="answering",
                    capability="answer",
                    preferred_agent_id=aid,
                    supplement=True,
                )
                for aid in authors
            )
            run.stage = "answering"
            _ev(run, "supplement_triggered", gap=gap, confidence=conf)
        else:
            authors = [
                aid for aid in dict.fromkeys(a.agent_id for a in run.answers)
                if aid not in run.degraded_agents
            ]
            objection_tasks = [
                TaskItem(
                    task_id=uuid.uuid4().hex[:10],
                    run_id=run.run_id,
                    stage="objecting",
                    capability="objection",
                    preferred_agent_id=aid,
                )
                for aid in authors
            ]
            run.tasks.extend(objection_tasks)
            run.stage = "objecting"
            _ev(run, "stage", frm="merging", to="objecting")

    elif run.stage == "objecting":
        # v0.4.1 归档失败不能把 run 卡在 objecting 2/2：记录错误并收尾，UI 能看见原因
        try:
            archive_path = _write_markdown_archive(run)
            run.output_path = str(archive_path)
            _ev(run, "archived", path=str(archive_path))
        except Exception as exc:
            run.error = f"archive_failed: {exc}"
            _ev(run, "archive_failed", error=str(exc))
        run.stage = "completed"


def _current_blocker(run: BoardRun, now: float) -> dict[str, Any] | None:
    """单字段卡点：让"卡在谁/卡在哪"一眼可见，无需侧面推断。"""
    if run.stage in ("completed", "failed"):
        return None
    if run.stage == "paused":
        return {"kind": "paused", "waiting_on": [], "detail": run.paused_reason or "paused"}
    if run.stage == "waiting_quorum":
        return {"kind": "waiting_quorum", "waiting_on": list(run.required_agents), "detail": "等待在线法定人数"}
    cur = run.paused_stage if run.paused_stage else run.stage
    tasks = [t for t in run.tasks if t.stage == cur]
    if not tasks:
        return {"kind": "stage_transition", "waiting_on": [], "detail": f"stage={cur} 任务尚未生成"}
    waiting = [(t.assigned_to or t.preferred_agent_id or "?") for t in tasks if t.status != "completed"]
    if waiting:
        return {"kind": "waiting_agent", "waiting_on": waiting, "detail": f"stage={cur}"}
    return {
        "kind": "board_stuck",
        "waiting_on": [],
        "detail": f"stage={cur} 全部任务已完成但未推进（归档/推进报错，需人工干预）",
    }


def _current_turn(run: BoardRun) -> dict[str, Any]:
    """当前轮到谁：网页上直观显示"这一轮在等哪个 agent"。"""
    if run.stage in ("completed", "failed"):
        return {"stage": run.stage, "waiting_on": [], "label": "已结束", "tasks": []}
    if run.stage == "waiting_quorum":
        return {
            "stage": "waiting_quorum",
            "waiting_on": list(run.required_agents),
            "label": "等待集结（" + ("、".join(run.required_agents) or "任意在线 agent") + "）",
            "tasks": [],
        }
    stage = run.paused_stage if run.stage == "paused" and run.paused_stage else run.stage
    tasks = [t for t in run.tasks if t.stage == stage and t.status not in ("completed", "dropped")]
    waiting: list[str] = []
    detail: list[dict[str, Any]] = []
    for t in tasks:
        who = t.assigned_to or t.preferred_agent_id or "?"
        if who not in waiting:
            waiting.append(who)
        detail.append(
            {
                "task_id": t.task_id,
                "agent_id": who,
                "status": t.status,
                "target_answer_id": t.target_answer_id,
            }
        )
    suffix = "（" + "、".join(waiting) + "）" if waiting else "（推进中）"
    return {"stage": stage, "waiting_on": waiting, "label": stage + suffix, "tasks": detail}


def _serialize_run(run: BoardRun) -> dict[str, Any]:
    hide_authors = run.stage in ("waiting_quorum", "answering", "reviewing")
    # v0.4.3 作答阶段对所有人隐藏答案正文（防后答者被锚定），评审阶段再解密
    hide_content = run.stage in ("waiting_quorum", "answering")
    answers_view = [
        {
            "answer_id": a.answer_id,
            "agent_id": None if hide_authors else a.agent_id,
            "content": None if hide_content else a.content,
            "content_len": len(a.content),
            "hidden": hide_content,
        }
        for a in run.answers
    ]
    current_stage = run.paused_stage if run.stage == "paused" and run.paused_stage else run.stage
    current_tasks = [t for t in run.tasks if t.stage == current_stage]
    done_count = sum(1 for t in current_tasks if t.status == "completed")
    blocked_view = [
        {
            "task_id": t.task_id,
            "stage": t.stage,
            "status": t.status,
            "agent_id": t.preferred_agent_id if t.status != "blocked" else (t.assigned_to or t.preferred_agent_id),
            "blocked_reason": t.blocked_reason,
            "blocked_at": t.blocked_at,
            "retries": max(0, t.attempts - 1),
        }
        for t in run.tasks
        if t.status in ("blocked", "dropped")
    ]
    return {
        "run_id": run.run_id,
        "question": run.question,
        "required_agents": run.required_agents,
        "min_participants": run.min_participants,
        "participants": run.participants,
        "merger_id": run.merger_id,
        "rubric": run.rubric,
        "stage": run.stage,
        "absent_agents": run.absent_agents,
        "error": run.error,
        "created_at": run.created_at,
        "paused_reason": run.paused_reason,
        "paused_stage": run.paused_stage,
        "require_unattended": run.require_unattended,
        "budget": {
            "elapsed_sec": round(time.time() - run.started_at, 1),
            "max_wall_sec": round(run.max_wall_sec or RUN_MAX_WALL_SEC, 1),
            "tokens_used": run.tokens_used,
            "max_tokens": run.max_tokens or RUN_MAX_TOKENS,
            "killed": run.killed,
            "budget_paused": run.budget_paused,
        },
        "degraded_agents": run.degraded_agents,
        "blocked_tasks": blocked_view,
        "progress": {
            "current_stage_tasks": f"{done_count}/{len(current_tasks)}",
            "answers": len(run.answers),
            "reviews": len(run.reviews),
            "merged": run.final is not None,
            "objections": len(run.objections),
            "blocked": len(blocked_view),
        },
        "tasks": [
            {
                "task_id": t.task_id,
                "stage": t.stage,
                "status": t.status,
                "preferred_agent_id": t.preferred_agent_id,
                "assigned_to": t.assigned_to,
                "target_answer_id": t.target_answer_id,
                "attempts": t.attempts,
                "retries": max(0, t.attempts - 1),
                "orphaned": t.orphaned,
                "lease_id": t.lease_id,
                "lease_expires_at": t.lease_expires_at,
                "ack_deadline": t.ack_deadline,
                "running_since": t.running_since,
                "pending_since": t.pending_since,
                "blocked_at": t.blocked_at,
                "blocked_reason": t.blocked_reason,
            }
            for t in run.tasks
        ],
        "score_board": run.score_board,
        "top2_answer_ids": run.top2_answer_ids,
        "supplement_done": run.supplement_done,
        "supplement_answer_ids": run.supplement_answer_ids,
        "answers": answers_view,
        "reviews": [asdict(r) for r in run.reviews],
        "final": asdict(run.final) if run.final else None,
        "objections": [asdict(o) for o in run.objections],
        "output_path": run.output_path,
        "mode": run.mode,
        "current_blocker": _current_blocker(run, time.time()),
        "current_turn": _current_turn(run),
    }


# ---------------------------------------------------------------------------
# Worker Protocol Endpoints (Register, Heartbeat, List, Claim, Submit)
# ---------------------------------------------------------------------------

@app.post("/workers/register")
def register_worker(req: RegisterWorkerRequest) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        caps = list(dict.fromkeys(c.strip() for c in req.capabilities if c.strip()))
        existing = _WORKERS.get(req.agent_id.strip())
        mode = req.execution_mode or (existing.execution_mode if existing else "resident_bridge")
        scheme = req.scheme or (existing.scheme if existing else "worker")
        bridge_url = req.bridge_url if req.bridge_url is not None else (existing.bridge_url if existing else None)
        worker = WorkerInfo(
            agent_id=req.agent_id.strip(),
            role=req.role.strip(),
            capabilities=caps,
            status="online",
            registered_at=now,
            last_heartbeat=now,
            execution_mode=mode,
            bridge_url=bridge_url,
            scheme=scheme,
        )
        if existing is not None:
            # 重新注册只刷新身份与在线状态，不洗掉服务端记录的失败/隔离惩罚。
            worker.fail_streak = existing.fail_streak
            worker.quarantined_until = existing.quarantined_until
        _WORKERS[worker.agent_id] = worker
        _gev("worker_registered", agent=worker.agent_id, capabilities=caps, execution_mode=mode, scheme=scheme)
        for run in _RUNS.values():
            if run.stage == "waiting_quorum":
                _evaluate_quorum(run, now)
        return {
            "ok": True,
            "agent_id": worker.agent_id,
            "status": worker.status,
            "heartbeat_ttl_sec": HEARTBEAT_TTL_SEC,
        }


@app.post("/workers/heartbeat")
def worker_heartbeat(req: HeartbeatRequest) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        worker = _WORKERS.get(req.agent_id.strip())
        if not worker:
            raise HTTPException(status_code=404, detail="Worker not registered")
        worker.last_heartbeat = now
        worker.status = "online"
        _sweep_expired(now)
        return {"ok": True, "agent_id": worker.agent_id, "status": worker.status}


@app.post("/workers/{agent_id}/mode")
def set_worker_mode(agent_id: str, req: SetModeRequest) -> dict[str, Any]:
    """v0.4 标注执行形态：resident_bridge=可无人值守；human_in_loop=需人工接管。"""
    with _LOCK:
        w = _WORKERS.get(agent_id)
        if not w:
            raise HTTPException(status_code=404, detail="Worker not registered")
        w.execution_mode = req.execution_mode
        if req.bridge_url is not None:
            w.bridge_url = req.bridge_url
        _gev("worker_mode_changed", agent=agent_id, execution_mode=req.execution_mode, bridge_url=w.bridge_url)
        return {"ok": True, "agent_id": agent_id, "execution_mode": w.execution_mode, "bridge_url": w.bridge_url}


def _is_loopback_url(url: str) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        host = (p.hostname or "").lower()
        return p.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _record_command(agent_id: str, cmd: str, cmd_id: str, ok: bool, receipt: dict[str, Any]) -> None:
    with _LOCK:
        _COMMAND_AUDIT.append(
            {"ts": time.time(), "agent_id": agent_id, "cmd": cmd, "cmd_id": cmd_id, "ok": ok, "receipt": receipt}
        )
        _gev("worker_command", agent=agent_id, cmd=cmd, cmd_id=cmd_id, ok=ok)


def _bridge_post(bridge_url: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        bridge_url.rstrip("/") + "/cmd",
        data=data,
        headers={"Content-Type": "application/json", "X-Bridge-Token": BRIDGE_TOKEN},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=BRIDGE_TIMEOUT_SEC) as resp:
        return json.loads(resp.read().decode("utf-8"))


@app.post("/workers/{agent_id}/command")
def worker_command(agent_id: str, req: WorkerCommandRequest) -> dict[str, Any]:
    """v0.6.0 P2 / v0.6.1：把控制指令下发给 worker 的本地 bridge。

    安全：loopback only、共享 token、指令白名单、**回执签名必填 + 新鲜度检查**、全量审计、
    `cmd_id` 幂等缓存（重复下发回放首次回执，不重复执行）。
    """
    cmd_id = req.cmd_id or uuid.uuid4().hex[:10]
    now = time.time()
    cache_key = (agent_id, cmd_id)
    with _LOCK:
        cached = _COMMAND_CACHE.get(cache_key)
        if cached is not None and now - cached["ts"] < COMMAND_CACHE_TTL_SEC:
            if cached["response"].get("cmd") != req.cmd:
                _record_command(agent_id, req.cmd, cmd_id, False, {"error": "cmd_id_conflict"})
                raise HTTPException(status_code=409, detail="cmd_id already used for a different command")
            return cached["response"]
    if req.cmd not in BRIDGE_COMMANDS:
        _record_command(agent_id, req.cmd, cmd_id, False, {"error": "bad_cmd"})
        raise HTTPException(status_code=400, detail=f"cmd must be one of {list(BRIDGE_COMMANDS)}")
    with _LOCK:
        w = _WORKERS.get(agent_id)
        if not w:
            _record_command(agent_id, req.cmd, cmd_id, False, {"error": "unknown_worker"})
            raise HTTPException(status_code=404, detail="Worker not registered")
        bridge_url = w.bridge_url
        bridge_version = w.bridge_version
        if not bridge_url:
            _record_command(agent_id, req.cmd, cmd_id, False, {"error": "no_bridge"})
            raise HTTPException(status_code=409, detail="worker has no bridge_url（human_in_loop 不可控）")
        if not _is_loopback_url(bridge_url):
            _record_command(agent_id, req.cmd, cmd_id, False, {"error": "non_loopback"})
            raise HTTPException(status_code=409, detail="bridge_url must be loopback (127.0.0.1/localhost)")
    payload = {"cmd_id": cmd_id, "agent_id": agent_id, "cmd": req.cmd, "params": req.params}
    try:
        receipt = _bridge_post(bridge_url, payload)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        _record_command(agent_id, req.cmd, cmd_id, False, {"http_error": exc.code, "detail": detail})
        raise HTTPException(status_code=502, detail=f"bridge rejected: {exc.code} {detail}")
    except Exception as exc:
        _record_command(agent_id, req.cmd, cmd_id, False, {"error": str(exc)[:300]})
        raise HTTPException(status_code=502, detail=f"bridge unreachable: {exc}")
    sig = receipt.get("sig")
    if not sig:
        if not ALLOW_UNSIGNED_RECEIPTS:
            _record_command(agent_id, req.cmd, cmd_id, False, {"error": "missing_signature"})
            raise HTTPException(status_code=502, detail="bridge receipt has no signature（v0.6.1 起必填）")
        _gev("worker_command_unsigned", agent=agent_id, cmd=req.cmd, cmd_id=cmd_id)
    else:
        expected = hmac.new(
            BRIDGE_TOKEN.encode("utf-8"),
            f"{agent_id}|{cmd_id}|{req.cmd}|{receipt.get('applied_at')}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(str(sig), expected):
            _record_command(agent_id, req.cmd, cmd_id, False, {"error": "bad_signature"})
            raise HTTPException(status_code=502, detail="bad receipt signature")
        applied_at = receipt.get("applied_at")
        try:
            stale = applied_at is None or abs(now - float(applied_at)) > RECEIPT_MAX_AGE_SEC
        except (TypeError, ValueError):
            stale = True
        if stale:
            _record_command(agent_id, req.cmd, cmd_id, False, {"error": "stale_receipt", "applied_at": applied_at})
            raise HTTPException(status_code=502, detail="stale receipt (possible replay)")
    ok = bool(receipt.get("ok"))
    response = {"ok": ok, "agent_id": agent_id, "cmd": req.cmd, "cmd_id": cmd_id, "receipt": receipt}
    _record_command(agent_id, req.cmd, cmd_id, ok, receipt)
    with _LOCK:
        w.last_receipt = receipt
        _COMMAND_CACHE[cache_key] = {"ts": now, "response": response}
        if len(_COMMAND_CACHE) > 500:  # 简单修剪，防止无界增长
            cutoff = now - COMMAND_CACHE_TTL_SEC
            for key in [k for k, v in _COMMAND_CACHE.items() if v["ts"] < cutoff]:
                _COMMAND_CACHE.pop(key, None)
    return response


@app.get("/workers/{agent_id}/commands")
def worker_commands(agent_id: str) -> dict[str, Any]:
    with _LOCK:
        items = [c for c in _COMMAND_AUDIT if c["agent_id"] == agent_id]
        return {"agent_id": agent_id, "count": len(items), "commands": items}


@app.get("/workers/{agent_id}/bridge")
def worker_bridge_health(agent_id: str) -> dict[str, Any]:
    with _LOCK:
        w = _WORKERS.get(agent_id)
        if not w:
            raise HTTPException(status_code=404, detail="Worker not registered")
        url = w.bridge_url
    if not url:
        raise HTTPException(status_code=409, detail="worker has no bridge_url")
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=BRIDGE_TIMEOUT_SEC) as resp:
            return {"ok": True, "agent_id": agent_id, "bridge_url": url, "health": json.loads(resp.read().decode())}
    except Exception as exc:
        return {"ok": False, "agent_id": agent_id, "bridge_url": url, "error": str(exc)[:300]}


@app.post("/workers/{agent_id}/state")
def worker_state(agent_id: str, req: WorkerStateRequest) -> dict[str, Any]:
    """v0.8.0：执行适配器上报细粒度状态；ready=False 会被 _worker_available 采纳，不再只靠心跳。"""
    with _LOCK:
        w = _WORKERS.get(agent_id)
        if not w:
            raise HTTPException(status_code=404, detail="Worker not registered")
        w.adapter_state = dict(req.state)
        _gev("worker_state", agent=agent_id, phase=req.state.get("phase"), ready=req.state.get("ready"))
        return {"ok": True, "agent_id": agent_id, "ready": _worker_available(w, time.time())}


# ---------- v0.8.1 CDP 接入面板：把“接一个网页客户端”也变成按钮 ----------
_CDP_BROWSERS: dict[int, subprocess.Popen] = {}
_CDP_WORKERS: dict[str, subprocess.Popen] = {}
_CDP_LOCK = threading.Lock()
CDP_BASE = Path(__file__).parent
# 让浏览器/worker 脱离 board 进程树：board 重启不会把它们一起带走。
# DSH 的后台任务可能把子进程放进 Job 对象，必须再带 CREATE_BREAKAWAY_FROM_JOB 才能真正脱离；
# 某些 Job 禁止 breakaway 时会失败，此时退回普通 detached。
_DETACH_FLAGS = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_BREAKAWAY_FLAG = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB


def _popen_detached(args: list[str], **kwargs: Any) -> subprocess.Popen:
    try:
        return subprocess.Popen(args, creationflags=_DETACH_FLAGS | _BREAKAWAY_FLAG, **kwargs)
    except OSError:
        return subprocess.Popen(args, creationflags=_DETACH_FLAGS, **kwargs)


def _is_loopback_request(request: Request) -> bool:
    host = getattr(request.client, "host", "") if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost")


def _cdp_alive(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:
        return False


def _find_browser_exe() -> str | None:
    cands = [
        os.getenv("CDP_BROWSER", ""),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for c in cands:
        if c and Path(c).exists():
            return c
    return None


class CdpPortRequest(BaseModel):
    port: int = Field(..., ge=1, le=65535)


class CdpBrowserRequest(CdpPortRequest):
    url: str = "https://www.workbuddy.cn/app"
    profile: str = ""


class CdpSelftestRequest(CdpPortRequest):
    agent_id: str = "cdp_probe"
    adapter: str = ""
    prompt: str = "用一句话介绍你自己"
    timeout_sec: float = 120.0


class CdpWorkerStartRequest(CdpPortRequest):
    agent_id: str = Field(..., min_length=1)
    adapter: str = ""
    url: str = ""
    role: str = "CDP Worker"
    capabilities: str = "answer,review,objection"


class CdpWorkerStopRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)


@app.post("/cdp/browser/start")
def cdp_browser_start(req: CdpBrowserRequest, request: Request) -> dict[str, Any]:
    """一个按钮启动带调试端口的浏览器/客户端；已开则直接返回 already。"""
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    if _MODE != "cdp":
        raise HTTPException(status_code=409, detail="当前是 worker 模式；请先在前端切到 CDP 网页模式")
    if _cdp_alive(req.port):
        return {"ok": True, "already": True, "port": req.port}
    exe = _find_browser_exe()
    if not exe:
        raise HTTPException(status_code=500, detail="找不到 Edge/Chrome；可用 CDP_BROWSER 指定")
    profile = Path(req.profile) if req.profile else (CDP_BASE / ".cdp-profiles" / f"p{req.port}")
    profile.mkdir(parents=True, exist_ok=True)
    proc = _popen_detached([
        exe,
        f"--remote-debugging-port={req.port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        req.url,
    ], cwd=str(CDP_BASE))
    with _CDP_LOCK:
        _CDP_BROWSERS[req.port] = proc
    okay = False
    for _ in range(40):
        if _cdp_alive(req.port):
            okay = True
            break
        time.sleep(0.25)
    return {"ok": okay, "pid": proc.pid, "port": req.port, "profile": str(profile), "url": req.url,
            "output": f"浏览器已启动（pid {proc.pid}，端口 {req.port}）。请在弹出的窗口里登录对应网站。"}


@app.post("/cdp/browser/stop")
def cdp_browser_stop(req: CdpPortRequest, request: Request) -> dict[str, Any]:
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    with _CDP_LOCK:
        proc = _CDP_BROWSERS.pop(req.port, None)
    if proc is None:
        raise HTTPException(status_code=404, detail="这个端口不是本面板启动的")
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        pass
    return {"ok": True, "output": f"端口 {req.port} 的浏览器已停止"}


@app.post("/cdp/probe")
def cdp_probe(req: CdpPortRequest, request: Request) -> dict[str, Any]:
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    script = CDP_BASE / "examples" / "cdp_probe.py"
    proc = subprocess.run([sys.executable, str(script), "--port", str(req.port)],
                          cwd=str(CDP_BASE), capture_output=True, text=True, encoding="utf-8", timeout=60)
    return {"ok": proc.returncode == 0,
            "output": (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")}


@app.post("/cdp/probe-deep")
def cdp_probe_deep(req: CdpPortRequest, request: Request) -> dict[str, Any]:
    """输入区深度探测：处理 contenteditable 输入框 + 图标按钮（豆包这类页面）。"""
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    script = CDP_BASE / "examples" / "cdp_probe_deep.py"
    proc = subprocess.run([sys.executable, str(script), "--port", str(req.port)],
                          cwd=str(CDP_BASE), capture_output=True, text=True, encoding="utf-8", timeout=90)
    return {"ok": proc.returncode == 0,
            "output": (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")}


@app.post("/cdp/selftest")
def cdp_selftest(req: CdpSelftestRequest, request: Request) -> dict[str, Any]:
    """干跑：只注入一条 prompt 并提取结果，不接白板。"""
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    script = CDP_BASE / "examples" / "cdp_worker.py"
    args = [sys.executable, str(script), "--cdp-port", str(req.port),
            "--agent-id", req.agent_id, "--selftest", req.prompt]
    if req.adapter:
        args += ["--adapter", req.adapter]
    try:
        proc = subprocess.run(args, cwd=str(CDP_BASE), capture_output=True, text=True,
                              encoding="utf-8", timeout=req.timeout_sec)
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": f"干跑超时（{req.timeout_sec:.0f}s）：页面可能一直判 busy"}
    return {"ok": proc.returncode == 0,
            "output": (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")}


@app.post("/cdp/workers/start")
def cdp_worker_start(req: CdpWorkerStartRequest, request: Request) -> dict[str, Any]:
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    if _MODE != "cdp":
        raise HTTPException(status_code=409, detail="当前是 worker 模式；请先在前端切到 CDP 网页模式")
    if not _cdp_alive(req.port):
        # 白板重启后浏览器可能被带走：④ 按钮顺手把浏览器拉起来，用户只点一次
        if not req.url:
            raise HTTPException(status_code=409, detail=f"端口 {req.port} 没有 CDP（先点①启动浏览器）")
        cdp_browser_start(CdpBrowserRequest(port=req.port, url=req.url), request)
        if not _cdp_alive(req.port):
            raise HTTPException(status_code=502, detail=f"端口 {req.port} 启动浏览器后仍不可达")
    with _CDP_LOCK:
        old = _CDP_WORKERS.pop(req.agent_id, None)
    if old is not None:
        try:
            old.terminate()
        except Exception:
            pass
    board_url = f"http://127.0.0.1:{os.getenv('BOARD_PORT', '8765')}"
    script = CDP_BASE / "examples" / "cdp_worker.py"
    args = [sys.executable, str(script), "--board", board_url, "--agent-id", req.agent_id,
            "--cdp-port", str(req.port), "--role", req.role, "--capabilities", req.capabilities]
    if req.adapter:
        args += ["--adapter", req.adapter]
    if req.url:
        args += ["--url", req.url]
    log_dir = CDP_BASE / ".cdp-logs"
    log_dir.mkdir(exist_ok=True)
    log_file = open(log_dir / f"{req.agent_id}.log", "a", encoding="utf-8")
    proc = _popen_detached(args, cwd=str(CDP_BASE), stdout=log_file, stderr=subprocess.STDOUT)
    with _CDP_LOCK:
        _CDP_WORKERS[req.agent_id] = proc
    return {"ok": True, "pid": proc.pid,
            "output": f"CDP Worker「{req.agent_id}」已启动（pid {proc.pid}），端口 {req.port}；日志：.cdp-logs/{req.agent_id}.log"}


@app.post("/cdp/workers/stop")
def cdp_worker_stop(req: CdpWorkerStopRequest, request: Request) -> dict[str, Any]:
    if not _is_loopback_request(request):
        raise HTTPException(status_code=403, detail="loopback only")
    with _CDP_LOCK:
        proc = _CDP_WORKERS.pop(req.agent_id, None)
    if proc is None:
        raise HTTPException(status_code=404, detail="这个 Agent 不是本面板启动的")
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        pass
    return {"ok": True, "output": f"CDP Worker「{req.agent_id}」已停止"}


@app.get("/cdp/workers")
def cdp_workers() -> dict[str, Any]:
    with _CDP_LOCK:
        workers = [{"agent_id": k, "pid": p.pid, "alive": p.poll() is None}
                   for k, p in _CDP_WORKERS.items()]
        browsers = [{"port": k, "pid": p.pid, "alive": p.poll() is None}
                    for k, p in _CDP_BROWSERS.items()]
    return {"workers": workers, "browsers": browsers}


@app.get("/workers")
def list_workers() -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        items = [
            {
                "agent_id": w.agent_id,
                "role": w.role,
                "capabilities": w.capabilities,
                "status": w.status,
                "ready": _worker_available(w, now),
                "quarantined_until": w.quarantined_until,
                "fail_streak": w.fail_streak,
                "last_ack_at": w.last_ack_at,
                "last_task_at": w.last_task_at,
                "last_stall_reason": w.last_stall_reason,
                "execution_mode": w.execution_mode,
                "scheme": w.scheme,
                "bridge_url": w.bridge_url,
                "bridge_ready": w.bridge_ready,
                "bridge_checked_at": w.bridge_checked_at,
                "bridge_version": w.bridge_version,
                "last_receipt": w.last_receipt,
                "adapter_state": w.adapter_state,
                "unattended": w.execution_mode == "resident_bridge",
                "seconds_since_heartbeat": round(now - w.last_heartbeat, 2),
            }
            for w in _WORKERS.values()
        ]
        online_count = sum(1 for w in _WORKERS.values() if w.status == "online")
        ready_count = sum(1 for w in _WORKERS.values() if _worker_available(w, now))
        quarantined = [w.agent_id for w in _WORKERS.values() if w.quarantined_until and now < w.quarantined_until]
        return {
            "online_count": online_count,
            "ready_count": ready_count,
            "quarantined": quarantined,
            "total_count": len(items),
            "heartbeat_ttl_sec": HEARTBEAT_TTL_SEC,
            "ack_timeout_sec": ACK_TIMEOUT_SEC,
            "workers": items,
        }


@app.get("/runs")
def list_runs(stage: str | None = None) -> dict[str, Any]:
    """run 摘要列表，可按 stage 过滤，按创建时间倒序。"""
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        runs = sorted(_RUNS.values(), key=lambda r: r.created_at, reverse=True)
        items = []
        for r in runs:
            if stage and r.stage != stage:
                continue
            cur = [t for t in r.tasks if t.stage == r.stage]
            done = sum(1 for t in cur if t.status == "completed")
            items.append(
                {
                    "run_id": r.run_id,
                    "question": r.question,
                    "stage": r.stage,
                    "created_at": r.created_at,
                    "participants": r.participants,
                    "current_stage_tasks": f"{done}/{len(cur)}",
                    "current_turn": _current_turn(r)["label"],
                    "waiting_on": _current_turn(r)["waiting_on"],
                    "supplement_done": r.supplement_done,
                    "output_path": r.output_path,
                    "paused_reason": r.paused_reason,
                    "degraded_agents": r.degraded_agents,
                    "blocked_tasks": sum(1 for t in r.tasks if t.status == "blocked"),
                }
            )
        return {"count": len(items), "runs": items}


def _claim_once(agent_id: str, run_id: str | None) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        worker = _WORKERS.get(agent_id.strip())
        if not worker or worker.status != "online":
            raise HTTPException(status_code=403, detail="Worker must be registered and online")
        if not _worker_available(worker, now):
            # 只有真正被隔离才报 quarantined；bridge 暂停/适配器忙不是隔离，不能误报原因。
            if worker.quarantined_until is not None and now < worker.quarantined_until:
                reason = "quarantined"
            elif worker.bridge_ready is False:
                reason = "bridge_not_ready"
            elif worker.adapter_state is not None and worker.adapter_state.get("ready") is False:
                reason = "adapter_not_ready"
            else:
                reason = "not_ready"
            return {
                "has_task": False,
                "reason": reason,
                "quarantined_until": worker.quarantined_until,
                "fail_streak": worker.fail_streak,
            }

        if run_id:
            scoped_run = _RUNS.get(run_id)
            if scoped_run is None:
                # 明确指定 run_id 时只在该 run 内领取；不存在就返回空，不能回退到其他 run。
                return {"has_task": False, "reason": "run_not_found"}
            runs = [scoped_run]
        else:
            runs = list(_RUNS.values())
        for run in runs:
            if run.stage in ("waiting_quorum", "completed", "failed", "paused"):
                continue

            # Prefer tasks specifically assigned to this worker first, then orphaned/reassigned tasks
            ordered_tasks = sorted(
                run.tasks,
                key=lambda t: (0 if t.preferred_agent_id == worker.agent_id else 1),
            )
            for task in ordered_tasks:
                if not _is_worker_eligible(run, task, worker):
                    continue
                if task.attempts > MAX_TASK_RETRIES:
                    _block_exhausted(run, task, now, "retry_exhausted")
                    continue
                # v0.4：claim 只到 awaiting_ack，必须 ACK 才进入 running（假在线在这里被拦住）
                task.status = "awaiting_ack"
                task.assigned_to = worker.agent_id
                task.lease_id = uuid.uuid4().hex[:12]
                task.ack_deadline = now + ACK_TIMEOUT_SEC
                task.lease_expires_at = task.ack_deadline
                task.running_since = None
                task.attempts += 1
                _ev(run, "claimed", task=task.task_id, agent=worker.agent_id, lease=task.lease_id,
                    ack_deadline=task.ack_deadline)
                return {
                    "has_task": True,
                    "task_id": task.task_id,
                    "lease_id": task.lease_id,
                    "run_id": run.run_id,
                    "stage": task.stage,
                    "status": task.status,
                    "ack_deadline": task.ack_deadline,
                    "ack_timeout_sec": ACK_TIMEOUT_SEC,
                    "exec_timeout_sec": _exec_timeout(task.stage),
                    "lease_expires_at": task.lease_expires_at,
                    "attempts": task.attempts,
                    "payload": _build_task_payload(run, task),
                }

        return {"has_task": False}


@app.post("/tasks/claim")
def claim_task(req: ClaimTaskRequest) -> dict[str, Any]:
    """v0.4 支持长轮询：wait_sec>0 时最多阻塞这么久等任务（常驻桥用长轮询替代短轮询）。"""
    deadline = time.time() + min(req.wait_sec, 60.0)
    while True:
        res = _claim_once(req.agent_id, req.run_id)
        if res.get("has_task") or time.time() >= deadline:
            return res
        time.sleep(0.5)


@app.post("/tasks/ack")
def ack_task(req: AckTaskRequest) -> dict[str, Any]:
    """v0.4 领取确认：ACK 才把任务推进到 running，并开始执行计时。"""
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        worker = _WORKERS.get(req.agent_id.strip())
        if not worker or worker.status != "online":
            raise HTTPException(status_code=403, detail="Worker not registered or offline")
        target_run, target_task = _find_task(req.task_id)
        if not target_run or not target_task:
            raise HTTPException(status_code=404, detail="Task not found")
        if target_task.status != "awaiting_ack" or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail=f"Task not awaiting ack (status={target_task.status})")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        if target_task.ack_deadline is not None and now >= target_task.ack_deadline:
            raise HTTPException(status_code=409, detail="Ack deadline passed")
        target_task.status = "running"
        target_task.running_since = now
        target_task.lease_expires_at = now + _exec_timeout(target_task.stage)
        worker.last_ack_at = now
        # ACK 只代表开始执行，不代表成功；fail_streak 仅在 submit 成功后清零，
        # 避免 Worker 每次领取都 ACK、随后超时，却靠 ACK 逃避隔离。
        _ev(target_run, "acked", task=target_task.task_id, agent=worker.agent_id,
            lease_expires_at=target_task.lease_expires_at)
        return {
            "ok": True,
            "task_id": target_task.task_id,
            "status": target_task.status,
            "running_since": target_task.running_since,
            "exec_timeout_sec": _exec_timeout(target_task.stage),
            "lease_expires_at": target_task.lease_expires_at,
        }


@app.post("/tasks/submit")
def submit_task(req: SubmitTaskRequest) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        worker = _WORKERS.get(req.agent_id.strip())
        if not worker or worker.status != "online":
            raise HTTPException(status_code=403, detail="Worker not registered or offline")

        target_run: BoardRun | None = None
        target_task: TaskItem | None = None
        for run in _RUNS.values():
            for t in run.tasks:
                if t.task_id == req.task_id:
                    target_run = run
                    target_task = t
                    break
            if target_task:
                break

        if not target_run or not target_task:
            raise HTTPException(status_code=404, detail="Task not found")
        # P0 幂等键：仅同一 Worker 对同一任务的重试可回放（任务完成后网络重试也能拿到首次响应）；
        # 必须按任务 + Worker 隔离，否则同 run 的其他提交复用 key 会被误当成已提交。
        idem_key: tuple[str, str, str] | None = None
        if req.idempotency_key:
            idem_key = (target_task.task_id, worker.agent_id, req.idempotency_key)
            cached = target_run.idempotency.get(idem_key)
            if cached is not None:
                return cached
        if target_task.status not in ("awaiting_ack", "running") or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail="Task is not claimed by this worker")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        if target_task.stage != target_run.stage:
            raise HTTPException(status_code=409, detail="Run stage already moved")
        # v0.4：awaiting_ack 阶段直接交卷 = 隐式 ACK，避免快客户端被状态机卡住
        if target_task.status == "awaiting_ack":
            target_task.running_since = now
            _ev(target_run, "acked_implicit", task=target_task.task_id, agent=worker.agent_id)

        # v0.4.4 token 预算：客户端可选上报，未上报按 0 计
        tokens = int(req.payload.get("tokens", 0) or 0)
        if tokens > 0:
            target_run.tokens_used += tokens

        if target_task.stage == "answering":
            content = str(req.payload.get("content", "")).strip()
            if not content:
                raise HTTPException(status_code=400, detail="Missing payload.content")
            # v0.4.4 质量闸门：过短 / 与同 run 已有答案重复 -> 拒绝并计数，累计到上限转 stall 流程
            normalized = re.sub(r"\s+", "", content)
            gate_reason = None
            if len(content) < MIN_ANSWER_CHARS:
                gate_reason = f"too_short（{len(content)} < {MIN_ANSWER_CHARS} 字）"
            elif any(re.sub(r"\s+", "", a.content) == normalized for a in target_run.answers):
                gate_reason = "duplicate（与已提交答案重复）"
            if gate_reason:
                target_task.quality_rejects += 1
                _ev(target_run, "answer_rejected", task=target_task.task_id, agent=worker.agent_id,
                    reason=gate_reason, rejects=target_task.quality_rejects)
                if target_task.quality_rejects >= QUALITY_REJECT_LIMIT:
                    _handle_stall(target_run, target_task, now, "quality_gate")
                raise HTTPException(
                    status_code=422,
                    detail=f"质量闸门拒绝：{gate_reason}；累计 {target_task.quality_rejects} 次",
                )
            new_id = str(len(target_run.answers))
            target_run.answers.append(
                Answer(
                    answer_id=new_id,
                    agent_id=worker.agent_id,  # actual author recorded by controller
                    content=content,
                )
            )
            if target_task.supplement:
                target_run.supplement_answer_ids.append(new_id)

        elif target_task.stage == "reviewing":
            if worker.agent_id == target_task.excluded_agent_id:
                raise HTTPException(status_code=403, detail="禁止评审自己的答案")
            scores = req.payload.get("scores", {})
            # v0.4.4 rank 可选：单份答案评审无法横向排序，缺省记 0（不影响聚合）
            rank_raw = req.payload.get("rank")
            if rank_raw is None:
                _ev(target_run, "rank_missing", task=target_task.task_id, agent=worker.agent_id)
                rank_val = 0
            else:
                rank_val = int(rank_raw)
            target_run.reviews.append(
                Review(
                    reviewer_agent_id=worker.agent_id,
                    answer_id=str(target_task.target_answer_id),
                    scores={k: float(v) for k, v in scores.items()},
                    weaknesses=list(req.payload.get("weaknesses", [])),
                    suggestions=list(req.payload.get("suggestions", [])),
                    rank=rank_val,
                )
            )

        elif target_task.stage == "merging":
            final_answer = str(req.payload.get("final_answer", "")).strip()
            if not final_answer:
                raise HTTPException(status_code=400, detail="Missing payload.final_answer")
            unresolved = list(req.payload.get("unresolved", []))
            # v0.4.3 服务端置信度上限：评审稀疏 / 未决项多时不允许 merger 自报过高
            reviews_per_answer = len(target_run.reviews) / max(1, len(target_run.answers))
            cap = 0.95 - 0.05 * len(unresolved) - (0.10 if reviews_per_answer < 2 else 0.0)
            cap = round(max(0.30, min(0.95, cap)), 2)  # 两位小数，避免 0.7999999 误触补轮阈值
            asked = float(req.payload.get("confidence", 0.0))
            conf = min(asked, cap)
            if conf < asked:
                _ev(target_run, "confidence_clamped", asked=asked, capped=conf,
                    cap=round(cap, 3), reviews_per_answer=round(reviews_per_answer, 2))
            target_run.final = FinalResult(
                final_answer=final_answer,
                unresolved=unresolved,
                confidence=conf,
                top2_answer_ids=target_run.top2_answer_ids,
                score_board=target_run.score_board,
            )

        elif target_task.stage == "objecting":
            target_run.objections.append(
                ObjectionCheck(
                    agent_id=worker.agent_id,
                    agree=bool(req.payload.get("agree", True)),
                    objections=list(req.payload.get("objections", [])),
                    suggestions=list(req.payload.get("suggestions", [])),
                )
            )

        target_task.status = "completed"
        worker.last_task_at = now
        worker.fail_streak = 0
        _ack_task_notifications(target_task.task_id, "submitted")
        _ev(target_run, "submitted", task=target_task.task_id, agent=worker.agent_id, stage=target_task.stage)
        _advance_stage_if_ready(target_run)
        resp = {
            "ok": True,
            "run_id": target_run.run_id,
            "stage": target_run.stage,
            "output_path": target_run.output_path,
        }
        if idem_key is not None:
            target_run.idempotency[idem_key] = resp
        return resp


@app.post("/tasks/renew")
def renew_task(req: RenewTaskRequest) -> dict[str, Any]:
    """续期租约（初版不限次数）：每次延长一个 task_lease_sec 或指定 extend_sec。"""
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        worker = _WORKERS.get(req.agent_id.strip())
        if not worker or worker.status != "online":
            raise HTTPException(status_code=403, detail="Worker not registered or offline")
        target_run: BoardRun | None = None
        target_task: TaskItem | None = None
        for run in _RUNS.values():
            for t in run.tasks:
                if t.task_id == req.task_id:
                    target_run = run
                    target_task = t
                    break
            if target_task:
                break
        if not target_run or not target_task:
            raise HTTPException(status_code=404, detail="Task not found")
        if target_task.status not in ("awaiting_ack", "running") or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail="Task is not claimed by this worker")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        if target_task.status == "awaiting_ack":
            if target_task.ack_deadline is not None and now >= target_task.ack_deadline:
                raise HTTPException(status_code=409, detail="Ack deadline already passed")
            extend = req.extend_sec if req.extend_sec is not None else ACK_TIMEOUT_SEC
            target_task.ack_deadline = now + extend
            target_task.lease_expires_at = target_task.ack_deadline
            _ev(target_run, "renewed", task=target_task.task_id, agent=worker.agent_id,
                phase="awaiting_ack", ack_deadline=target_task.ack_deadline)
            return {
                "ok": True,
                "task_id": target_task.task_id,
                "lease_id": target_task.lease_id,
                "status": target_task.status,
                "ack_deadline": target_task.ack_deadline,
                "lease_expires_at": target_task.lease_expires_at,
            }
        if target_task.lease_expires_at is not None and now >= target_task.lease_expires_at:
            raise HTTPException(status_code=409, detail="Lease already expired")
        extend = req.extend_sec if req.extend_sec is not None else _exec_timeout(target_task.stage)
        target_task.lease_expires_at = now + extend
        _ev(target_run, "renewed", task=target_task.task_id, agent=worker.agent_id, lease_expires_at=target_task.lease_expires_at)
        return {
            "ok": True,
            "task_id": target_task.task_id,
            "lease_id": target_task.lease_id,
            "status": target_task.status,
            "lease_expires_at": target_task.lease_expires_at,
        }


@app.post("/tasks/release")
def release_task(req: ReleaseTaskRequest) -> dict[str, Any]:
    """P0 主动还书：owner 放弃已领任务立即回池，重置 orphan 计时，不必等租约到期。"""
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        worker = _WORKERS.get(req.agent_id.strip())
        if not worker or worker.status != "online":
            raise HTTPException(status_code=403, detail="Worker not registered or offline")
        target_run = None
        target_task = None
        for run in _RUNS.values():
            for t in run.tasks:
                if t.task_id == req.task_id:
                    target_run, target_task = run, t
                    break
            if target_task:
                break
        if not target_run or not target_task:
            raise HTTPException(status_code=404, detail="Task not found")
        if target_task.status not in ("awaiting_ack", "running") or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail="Task is not claimed by this worker")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        _ev(target_run, "released", task=target_task.task_id, agent=worker.agent_id)
        # 主动还书也算一次失败：计数 + 重试上限统一走 _handle_stall，避免 release 风暴无限重领
        _handle_stall(target_run, target_task, now, "released")
        return {"ok": True, "task_id": target_task.task_id, "status": target_task.status}


# ---------------------------------------------------------------------------
# Controller & Web UI Endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        online_workers = [w.agent_id for w in _WORKERS.values() if w.status == "online"]
        ready_workers = [w.agent_id for w in _WORKERS.values() if _worker_available(w, now)]
        blocked = sum(1 for r in _RUNS.values() for t in r.tasks if t.status == "blocked")
        paused = sum(1 for r in _RUNS.values() if r.stage == "paused")
        return {
            "status": "ok",
            "mode": "task_queue_active_workers",
            "version": "0.9.0",
            "build": BUILD_HASH,
            "host": HOST,
            "port": PORT,
            "inbox_dir": str(INBOX_DIR),
            "online_workers": online_workers,
            "ready_workers": ready_workers,
            "runs_count": len(_RUNS),
            "blocked_tasks": blocked,
            "paused_runs": paused,
            "notifications_unacked": sum(1 for n in _NOTIFICATIONS if not n.get("acked")),
            "ack_timeout_sec": ACK_TIMEOUT_SEC,
            "max_task_retries": MAX_TASK_RETRIES,
            "run_mode": _MODE,
        }


class ModeRequest(BaseModel):
    mode: Literal["cdp", "worker"]


@app.get("/mode")
def get_mode() -> dict[str, Any]:
    active = sum(1 for r in _RUNS.values() if r.stage not in ("completed", "failed", "paused"))
    return {"mode": _MODE, "active_runs": active}


@app.post("/mode")
def set_mode(req: ModeRequest) -> dict[str, Any]:
    """切换前端模式：只影响新 run，不打断进行中的 run（每个 run 创建时快照 mode）。"""
    global _MODE
    with _LOCK:
        _MODE = req.mode
        try:
            MODE_PATH.write_text(_MODE, encoding="utf-8")
        except Exception:
            pass
        # 切回 worker 模式时停掉面板拉起的 CDP worker，避免它继续挂心跳/抢任务（浏览器保留登录态）
        if req.mode == "worker":
            with _CDP_LOCK:
                procs = list(_CDP_WORKERS.values())
                _CDP_WORKERS.clear()
            for proc in procs:
                try:
                    proc.terminate()
                except Exception:
                    pass
        _gev("mode_switched", mode=_MODE)
    return {"ok": True, "mode": _MODE}


@app.get("/runs/{run_id}/events")
def run_events(run_id: str) -> dict[str, Any]:
    """P0: run 的 append-only 事件流水（SSE/遥测/审计的数据源）。"""
    with _LOCK:
        run = _RUNS.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run_id": run_id, "count": len(run.events), "events": list(run.events)}


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


@app.get("/runs/{run_id}/stream")
def stream_run(run_id: str) -> StreamingResponse:
    """v0.5.0 P1：SSE 推送 run 快照 + 新事件（只读；断开自动重连/前端回退轮询）。"""

    def gen():
        last_events = 0
        last_sig = None
        idle = 0.0
        while True:
            with _LOCK:
                run = _RUNS.get(run_id)
                if run is None:
                    yield _sse("gone", {"run_id": run_id})
                    return
                snap = _serialize_run(run)
                new_events = list(run.events[last_events:])
                last_events = len(run.events)
            if new_events:
                yield _sse("events", {"events": new_events})
            sig = hashlib.md5(
                json.dumps(snap, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()
            if sig != last_sig:
                last_sig = sig
                yield _sse("snapshot", snap)
                idle = 0.0
            else:
                idle += 1.0
                if idle >= 15.0:  # 心跳，防代理超时断开
                    idle = 0.0
                    yield ": keep-alive\n\n"
            time.sleep(1.0)

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.get("/notifications/stream")
def stream_notifications() -> StreamingResponse:
    """v0.5.0 P1：SSE 推送未读通知（网页红点/声音的数据源）。"""

    def gen():
        last_sig = None
        while True:
            with _LOCK:
                items = [dict(n) for n in _NOTIFICATIONS]
                unacked = [n for n in items if not n.get("acked")]
            sig = hashlib.md5(
                json.dumps([(n.get("id"), n.get("acked")) for n in items], sort_keys=True).encode()
            ).hexdigest()
            if sig != last_sig:
                last_sig = sig
                yield _sse("notifications", {"unacked": unacked, "total": len(items)})
            time.sleep(1.0)

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.get("/events")
def global_events() -> dict[str, Any]:
    """P0: 全局 worker 生命周期事件（register/offline/launch/stop）。"""
    with _LOCK:
        return {"count": len(_GLOBAL_EVENTS), "events": list(_GLOBAL_EVENTS)}


@app.get("/workers/registry")
def worker_registry() -> dict[str, Any]:
    """P3: 静态注册表 + 运行状态(pid/running) + health_probe 体检。"""
    entries = _load_registry()
    out = []
    for e in entries:
        aid = e.get("agent_id", "")
        pid = None
        running = False
        with _LOCK:
            p = _LAUNCHED.get(aid)
        if p is not None:
            pid = p.pid
            running = p.poll() is None
        elif e.get("pid"):
            pid = int(e["pid"])
            running = _pid_alive(pid)
        health = None
        hp = e.get("health_probe")
        if hp:
            try:
                urllib.request.urlopen(hp, timeout=2)
                health = "ok"
            except Exception:
                health = "fail"
        out.append({**e, "pid": pid, "running": running, "health": health})
    return {"count": len(out), "registry_path": str(REGISTRY_PATH), "workers": out}


@app.post("/workers/launch")
def launch_worker(req: LaunchWorkerRequest) -> dict[str, Any]:
    """P3: 一键拉起注册表中的常驻 worker（已运行则幂等返回）。"""
    entry = next((e for e in _load_registry() if e.get("agent_id") == req.agent_id), None)
    if not entry:
        raise HTTPException(status_code=404, detail="agent_id not in registry")
    with _LOCK:
        existing = _LAUNCHED.get(req.agent_id)
        if existing is not None and existing.poll() is None:
            return {"ok": True, "already_running": True, "pid": existing.pid}
    cmd = entry.get("launch_cmd") or []
    if not cmd:
        raise HTTPException(status_code=400, detail="registry entry missing launch_cmd")
    cwd = entry.get("cwd") or str(Path(__file__).parent)
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with _LOCK:
        _LAUNCHED[req.agent_id] = proc
    _gev("worker_launched", agent=req.agent_id, pid=proc.pid)
    return {"ok": True, "pid": proc.pid, "already_running": False}


@app.post("/workers/stop")
def stop_worker(req: StopWorkerRequest) -> dict[str, Any]:
    """P3: 停止 launcher 拉起的 worker（terminate→kill 兜底）。"""
    with _LOCK:
        proc = _LAUNCHED.get(req.agent_id)
    if proc is None:
        raise HTTPException(status_code=404, detail="worker not launched by launcher")
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    with _LOCK:
        _LAUNCHED.pop(req.agent_id, None)
    _gev("worker_stopped", agent=req.agent_id)
    return {"ok": True, "agent_id": req.agent_id}


@app.get("/notifications")
def list_notifications(since: float | None = None, unacked_only: bool = False) -> dict[str, Any]:
    """v0.4 阻塞通知：网页红点 / 声音 / 桌面通知同源。"""
    with _LOCK:
        items = [n for n in _NOTIFICATIONS if since is None or n.get("ts", 0) > since]
        if unacked_only:
            items = [n for n in items if not n.get("acked")]
        return {
            "count": len(items),
            "unacked": sum(1 for n in _NOTIFICATIONS if not n.get("acked")),
            "items": items,
        }


@app.post("/notifications/{notification_id}/ack")
def ack_notification(notification_id: str) -> dict[str, Any]:
    with _LOCK:
        for n in _NOTIFICATIONS:
            if n["id"] == notification_id:
                n["acked"] = True
                return {"ok": True, "id": notification_id}
        raise HTTPException(status_code=404, detail="Notification not found")


@app.post("/runs/{run_id}/kill")
def kill_run(run_id: str, req: KillRunRequest | None = None) -> dict[str, Any]:
    """v0.4.4 kill switch：立即终止 run，未完成任务标 dropped，通知全部消解。"""
    now = time.time()
    with _LOCK:
        run = _RUNS.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.stage in ("completed", "failed"):
            raise HTTPException(status_code=409, detail=f"Run already {run.stage}")
        reason = (req.reason if req else None) or "operator kill switch"
        for t in run.tasks:
            if t.status not in ("completed", "dropped"):
                t.status = "dropped"
                t.blocked_reason = "run_killed"
                t.assigned_to = None
                t.lease_id = None
                t.lease_expires_at = None
                t.ack_deadline = None
                t.running_since = None
        run.killed = True
        run.stage = "failed"
        run.error = f"killed: {reason}"
        _ev(run, "run_killed", reason=reason)
        _ack_run_notifications(run_id, "run_killed")
        return {"ok": True, "run_id": run_id, "stage": run.stage, "error": run.error}


@app.post("/runs/{run_id}/resume")
def resume_run(run_id: str) -> dict[str, Any]:
    """v0.4 人工恢复被阻塞暂停的 run：重置 blocked 任务、解除相关成员隔离。"""
    now = time.time()
    with _LOCK:
        run = _RUNS.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.stage != "paused":
            raise HTTPException(status_code=409, detail=f"Run is not paused (stage={run.stage})")
        resumed_stage = run.paused_stage
        for t in run.tasks:
            if t.status == "blocked":
                t.status = "pending"
                t.attempts = 0
                t.blocked_at = None
                t.blocked_reason = None
                t.assigned_to = None
                t.lease_id = None
                t.lease_expires_at = None
                t.ack_deadline = None
                t.running_since = None
                t.orphaned = True
                t.pending_since = now
        for aid in {t.preferred_agent_id for t in run.tasks if t.preferred_agent_id}:
            w = _WORKERS.get(aid or "")
            if w is not None:
                w.quarantined_until = None
                w.fail_streak = 0
        run.stage = resumed_stage or "answering"
        run.paused_reason = None
        run.paused_stage = None
        run.paused_at = None
        _ev(run, "run_resumed", stage=run.stage)
        _advance_stage_if_ready(run)
        return {"ok": True, "run_id": run_id, "stage": run.stage}


@app.post("/runs")
def create_run(req: CreateRunRequest) -> dict[str, Any]:
    now = time.time()
    required = list(dict.fromkeys(a.strip() for a in req.required_agents if a.strip()))
    merger_id = req.merger_id.strip() if req.merger_id and req.merger_id.strip() else None

    run = BoardRun(
        run_id=uuid.uuid4().hex[:8],
        question=req.question.strip(),
        required_agents=required,
        min_participants=req.min_participants,
        merger_id=merger_id,
        quorum_timeout_sec=req.quorum_timeout_sec,
        task_lease_sec=req.task_lease_sec,
        rubric=req.rubric,
        quorum_deadline=now + req.quorum_timeout_sec,
        require_unattended=req.require_unattended,
        max_wall_sec=req.max_wall_sec if req.max_wall_sec is not None else RUN_MAX_WALL_SEC,
        max_tokens=req.max_tokens if req.max_tokens is not None else RUN_MAX_TOKENS,
        started_at=now,
        mode=_MODE,
    )
    with _LOCK:
        # 方案隔离：必到/合并者如果登记在另一套方案，直接报错，避免跑到一半才发现
        for aid in required + ([merger_id] if merger_id else []):
            w = _WORKERS.get(aid)
            if w is not None and w.scheme != _MODE:
                raise HTTPException(
                    status_code=400,
                    detail=f"{aid} 属于 {w.scheme} 模式，当前是 {_MODE} 模式；请先切换模式或换 Agent",
                )
        _sweep_expired(now)
        _RUNS[run.run_id] = run
        _evaluate_quorum(run, now)

    return {
        "run_id": run.run_id,
        "stage": run.stage,
        "participants": run.participants,
        "absent_agents": run.absent_agents,
        "error": run.error,
        "require_unattended": run.require_unattended,
        "view_url": f"/runs/{run.run_id}/view",
    }


@app.get("/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        run = _RUNS.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        return _serialize_run(run)


@app.get("/", response_class=HTMLResponse)
def submit_page() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Multi-Agent 任务队列控制台</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 780px; margin: 36px auto; padding: 0 16px; line-height: 1.6; }
    label { display: block; margin-top: 12px; font-weight: 600; }
    textarea, input { width: 100%; padding: 8px; margin-top: 4px; box-sizing: border-box; font-size: 14px; }
    .row { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }
    button { margin-top: 18px; padding: 10px 20px; font-size: 15px; cursor: pointer; background: #2563eb; color: #fff; border: 0; border-radius: 6px; }
    .box { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px; margin-top: 12px; font-size: 13px; }
    .notif { background: #fef2f2; border: 1px solid #fca5a5; color: #991b1b; border-radius: 8px; padding: 10px 12px; margin-bottom: 8px; font-size: 13px; }
    .dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; background: #dc2626; margin-right: 6px; }
    .online { color: #15803d; font-weight: 600; }
    .offline { color: #991b1b; }
    .quarantined { color: #b45309; font-weight: 600; }
  </style>
</head>
<body>
  <h2>多 Agent 任务队列控制器（仅主动 Worker 参与）</h2>
  <div id="notif" class="notif" style="display:none"></div>
  <p style="color:#666;font-size:13px;">控制器不调用模型、绝不用 mock 补位；归档目录：<code>""" + str(INBOX_DIR) + """</code></p>
  <div class="box">
    <b>当前登记 Worker 名单：</b>
    <div id="workers">加载中...</div>
  </div>
  <div class="box" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
    <b>运行模式：</b><span id="mode_now">加载中…</span>
    <button onclick="setMode('cdp')" style="margin:0;padding:6px 14px;">CDP 网页模式</button>
    <button onclick="setMode('worker')" style="margin:0;padding:6px 14px;background:#475569;">驻留 Worker 模式</button>
    <span style="color:#666;font-size:12px;">切换只影响新 run；进行中的 run 不会被改动</span>
  </div>
  <label>讨论问题</label>
  <textarea id="question" rows="4">如何将这套方案让所有agent知晓以及最终成稿如何保存到obsidian</textarea>
  <label>必到 Agent ID（逗号分隔，留空则按下方最低人数自动匹配在线 Worker）</label>
  <input id="required_agents" value="" placeholder="留空自动匹配当前在线 Worker，例如: worker_1, worker_2" />
  <div class="row">
    <div>
      <label>最低答题人数</label>
      <input id="min_participants" type="number" value="2" min="2" max="3" />
    </div>
    <div>
      <label>集结超时（秒）</label>
      <input id="quorum_timeout_sec" type="number" value="60" min="1" />
    </div>
  </div>
  <p style="color:#666;font-size:12px;">任务租约已 deprecated（v0.6.1）：ACK 截止由 <code>ACK_TIMEOUT_SEC</code> 决定，执行超时按阶段 <code>EXEC_TIMEOUT_*</code> 配置，页面不再提供无效旋钮。</p>
  <label>合并 Agent ID（留空则自动匹配在线 merge 能力 Worker；2答题+1合并=3个Worker）</label>
  <input id="merger_id" value="" placeholder="留空自动匹配具备 merge 能力的在线 Worker" />
  <button id="submitBtn" onclick="submitRun()">发起讨论</button>

  <h2>CDP 接入（网页/套壳客户端）</h2>
  <div id="cdp_panel">
  <div class="row">
    <div>
      <label>Agent ID</label>
      <input id="cdp_agent" value="doubao" />
    </div>
    <div>
      <label>调试端口</label>
      <input id="cdp_port" type="number" value="9223" />
    </div>
    <div>
      <label>adapter 路径（可留空）</label>
      <input id="cdp_adapter" value="examples/adapters/workbuddy.json" />
    </div>
  </div>
  <div class="row">
    <div style="flex:2;">
      <label>启动网址（网页客户端用）</label>
      <input id="cdp_url" value="https://www.workbuddy.cn/app" />
    </div>
  </div>
  <div class="row" style="flex-wrap:wrap;">
    <button onclick="cdpCall('browser-start')">① 启动浏览器（带调试端口）</button>
    <button onclick="cdpCall('probe')">② 探测页面</button>
    <button onclick="cdpCall('probe-deep')">②b 深度探测输入区</button>
    <button onclick="cdpCall('selftest')">③ 干跑一个问题</button>
    <button onclick="cdpCall('worker-start')">④ 接进白板</button>
    <button onclick="cdpCall('worker-stop')">停止这个 Worker</button>
    <button onclick="cdpCall('browser-stop')">关闭浏览器</button>
  </div>
  <p style="color:#666;font-size:12px;">浏览器起来后先在窗口里登录豆包（只需一次，profile 会记住）；②确认能找到输入框/发送按钮/消息容器；③能拿到回答后再点④。</p>
  <pre id="cdp_out" style="background:#0f172a;color:#d1fae5;padding:10px;border-radius:8px;max-height:320px;overflow:auto;font-size:12px;">点上面的按钮，结果显示在这里。</pre>
  </div>
  <p id="run_mode_hint" style="color:#2563eb;font-size:13px;"></p>
  <script>
    async function loadWorkers() {
      const res = await fetch('/workers');
      const d = await res.json();
      const el = document.getElementById('workers');
      if (!d.workers.length) {
        el.innerHTML = '<span class="offline">暂无 Worker 注册，请先启动 agent_worker.py</span>';
        return;
      }
      el.innerHTML = d.workers.map(w =>
        `<span class="${w.status === 'online' ? (w.ready ? 'online' : 'quarantined') : 'offline'}">[${w.status}${w.ready ? '' : (w.quarantined_until ? '/隔离中' : '/不可用')}] ${w.agent_id}${w.scheme === 'cdp' ? '[CDP]' : '[Worker]'}${w.execution_mode === 'human_in_loop' ? '[需人工]' : '[常驻]'} (${w.role}: ${w.capabilities.join(',')})${w.fail_streak ? ' 失败' + w.fail_streak : ''}</span>`
      ).join(' | ');
    }
    loadWorkers();
    setInterval(loadWorkers, 2500);

    let lastNotifId = null;
    function beep() {
      try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'sine'; o.frequency.value = 880; g.gain.value = 0.08;
        o.connect(g); g.connect(ctx.destination); o.start(); o.stop(ctx.currentTime + 0.35);
      } catch (e) {}
    }
    async function loadNotifications() {
      try {
        const res = await fetch('/notifications?unacked_only=true');
        const d = await res.json();
        const el = document.getElementById('notif');
        if (!d.items.length) { el.style.display = 'none'; return; }
        el.style.display = 'block';
        el.innerHTML = `<b><span class="dot"></span>${d.items.length} 条 Worker 阻塞</b><br/>` + d.items.map(n =>
          `${n.agent_id} 卡在 ${n.stage}${n.needs_human ? ' · 需人工接管' : ''}，已重试 ${n.retries} 次（${n.reason}）`).join('<br/>');
        const newest = d.items[d.items.length - 1];
        if (newest.id !== lastNotifId) { lastNotifId = newest.id; beep(); }
      } catch (e) {}
    }
    loadNotifications();
    setInterval(loadNotifications, 2000);

    let CURRENT_MODE = 'worker';
    async function loadMode() {
      try {
        const d = await (await fetch('/mode')).json();
        CURRENT_MODE = d.mode;
        document.getElementById('mode_now').textContent =
          d.mode === 'cdp' ? 'CDP 网页模式' : '驻留 Worker 模式';
        document.getElementById('cdp_panel').style.display = d.mode === 'cdp' ? 'block' : 'none';
        const hint = document.getElementById('run_mode_hint');
        if (hint) hint.textContent = '本场 run 将使用：' + (d.mode === 'cdp'
          ? 'CDP 网页模式（只派给 CDP Agent）'
          : '驻留 Worker 模式（只派给 resident / human Agent）');
      } catch (e) {}
    }
    async function setMode(m) {
      const res = await fetch('/mode', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({mode: m})
      });
      const d = await res.json();
      if (!res.ok) { alert(d.detail || '切换失败'); return; }
      await loadMode();
    }
    loadMode();

    async function cdpCall(action) {
      const port = parseInt(document.getElementById('cdp_port').value, 10);
      const agent = document.getElementById('cdp_agent').value.trim();
      const adapter = document.getElementById('cdp_adapter').value.trim();
      const url = document.getElementById('cdp_url').value.trim();
      const map = {
        'browser-start': '/cdp/browser/start',
        'probe': '/cdp/probe',
        'probe-deep': '/cdp/probe-deep',
        'selftest': '/cdp/selftest',
        'worker-start': '/cdp/workers/start',
        'worker-stop': '/cdp/workers/stop',
        'browser-stop': '/cdp/browser/stop'
      };
      const out = document.getElementById('cdp_out');
      out.textContent = '执行中…';
      try {
        const res = await fetch(map[action], {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({port, agent_id: agent, adapter, url, prompt: '用一句话介绍你自己'})
        });
        const d = await res.json();
        out.textContent = d.output || JSON.stringify(d, null, 2);
      } catch (e) {
        out.textContent = '失败：' + e;
      }
    }

    async function submitRun() {
      const btn = document.getElementById('submitBtn');
      btn.disabled = true;
      btn.textContent = '提交中...';
      const payload = {
        question: document.getElementById('question').value,
        required_agents: document.getElementById('required_agents').value.split(',').map(s => s.trim()).filter(Boolean),
        min_participants: parseInt(document.getElementById('min_participants').value, 10),
        quorum_timeout_sec: parseFloat(document.getElementById('quorum_timeout_sec').value),
        merger_id: document.getElementById('merger_id').value.trim() || null
      };
      const res = await fetch('/runs', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (!res.ok) { alert(data.detail || '提交失败'); btn.disabled = false; btn.textContent = '发起讨论'; return; }
      window.location.href = data.view_url;
    }
  </script>
</body>
</html>"""


@app.get("/runs/{run_id}/view", response_class=HTMLResponse)
def result_page(run_id: str) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>任务队列进度 - {run_id}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 920px; margin: 32px auto; padding: 0 16px; line-height: 1.6; }}
    .card {{ border: 1px solid #ddd; border-radius: 8px; padding: 14px; margin-top: 16px; background: #fafafa; }}
    .badge {{ display: inline-block; padding: 2px 10px; border-radius: 12px; background: #dbeafe; color: #1e40af; font-weight: 600; }}
    .turn {{ background: #eff6ff; border: 1px solid #93c5fd; }}
    .turnname {{ font-size: 20px; font-weight: 700; color: #1d4ed8; }}
    .turnstage {{ color: #475569; font-size: 13px; }}
    .err {{ background: #fee2e2; color: #991b1b; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #fff; padding: 10px; border-radius: 6px; border: 1px solid #eee; }}
  </style>
</head>
<body>
  <p><a href="/">← 返回发起新讨论</a></p>
  <h2>Run: <code>{run_id}</code> <span id="stage" class="badge">加载中...</span></h2>
  <div id="app">正在加载...</div>
  <div id="evlog" class="card"><h3>实时事件流（SSE）</h3><pre id="evlines" style="max-height:220px;overflow:auto">连接中...</pre></div>
  <div id="agents" class="card"><h3>Agent 池</h3>加载中...</div>
  <script>
    const runId = {json.dumps(run_id)};
    let lastSig = '';
    let sse = null;
    let fallbackTimer = null;
    function fmtTime(ts) {{ return ts ? new Date(ts * 1000).toLocaleTimeString() : '-'; }}
    function appendEvents(events) {{
      if (!events || !events.length) return;
      const el = document.getElementById('evlines');
      if (!el.dataset.ready) {{ el.textContent = ''; el.dataset.ready = '1'; }}
      for (const e of events.slice(-80)) {{
        const who = e.agent || e.agent_id || e.preferred || '';
        const task = e.task || e.task_id || '';
        el.textContent += `[${{fmtTime(e.ts)}}] ${{e.kind}}${{who ? ' · ' + who : ''}}${{task ? ' · ' + task : ''}}\n`;
      }}
      el.scrollTop = el.scrollHeight;
      if (events.some(e => ['task_blocked', 'budget_notified', 'run_paused'].includes(e.kind))) beep();
    }}
    async function sendCmd(agentId, cmd) {{
      try {{
        const res = await fetch('/workers/' + agentId + '/command', {{
          method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{cmd: cmd}})
        }});
        const d = await res.json();
        appendEvents([{{ts: Date.now() / 1000, kind: 'cmd:' + cmd + ' -> ' + (res.ok ? 'ok' : 'fail')}}]);
        if (!res.ok) {{ const detail = d.detail; alert(Array.isArray(detail) ? JSON.stringify(detail) : (detail || '命令失败')); }}
        loadAgents();
      }} catch (e) {{ alert('命令失败: ' + e); }}
    }}
    async function loadAgents() {{
      try {{
        const res = await fetch('/workers');
        const d = await res.json();
        document.getElementById('agents').innerHTML = '<h3>Agent 池（有 bridge_url 的可下发控制）</h3>' + d.workers.map(w => {{
          const ctrls = w.bridge_url ? ['pause_claiming', 'resume_claiming', 'force_heartbeat', 'offline', 'reclaim'].map(c =>
            `<button onclick="sendCmd('${{w.agent_id}}','${{c}}')" style="margin:2px 4px 2px 0;font-size:12px">${{c}}</button>`).join('') : '';
          return `<div style="margin-bottom:6px">${{w.ready ? '🟢' : '🔴'}} <b>${{w.agent_id}}</b> ${{w.execution_mode === 'human_in_loop' ? '[需人工]' : '[常驻]'}} ｜ 能力 ${{w.capabilities.join('/')}} ｜ 心跳 ${{w.seconds_since_heartbeat}}s${{w.fail_streak ? ' ｜ 失败 ' + w.fail_streak : ''}}${{w.quarantined_until ? ' ｜ 隔离中' : ''}}${{w.bridge_url ? ' ｜ bridge ' + w.bridge_url : ''}}${{w.last_receipt ? ' ｜ 回执 ' + (w.last_receipt.ok ? 'ok' : 'fail') : ''}}<div>${{ctrls}}</div></div>`;
        }}).join('');
      }} catch (e) {{}}
    }}
    function connectSSE() {{
      try {{
        sse = new EventSource('/runs/' + runId + '/stream');
        sse.addEventListener('snapshot', ev => poll(JSON.parse(ev.data)));
        sse.addEventListener('events', ev => appendEvents(JSON.parse(ev.data).events));
        sse.addEventListener('gone', () => {{ if (sse) sse.close(); }});
        sse.onerror = () => {{
          appendEvents([{{ ts: Date.now() / 1000, kind: 'sse_disconnected -> 回退轮询' }}]);
          if (sse) {{ sse.close(); sse = null; }}
          if (!fallbackTimer) fallbackTimer = setInterval(() => poll(), 1500);
        }};
      }} catch (e) {{
        fallbackTimer = setInterval(() => poll(), 1500);
      }}
    }}
    setInterval(() => {{
      document.querySelectorAll('[data-exp]').forEach(el => {{
        const exp = parseFloat(el.getAttribute('data-exp'));
        if (!exp) return;
        el.textContent = Math.max(0, Math.round(exp - Date.now() / 1000)) + 's';
      }});
    }}, 1000);
    connectSSE();
    poll();
    loadAgents();
    setInterval(loadAgents, 5000);
    function beep() {{
      try {{
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.type = 'sine'; o.frequency.value = 660; g.gain.value = 0.09;
        o.connect(g); g.connect(ctx.destination); o.start(); o.stop(ctx.currentTime + 0.5);
      }} catch (e) {{}}
    }}
    async function resumeRun() {{
      await fetch('/runs/' + runId + '/resume', {{method: 'POST'}});
      poll();
    }}
    async function killRun() {{
      if (!confirm('确认强制终止这个 run？未完成的任务会被丢弃。')) return;
      await fetch('/runs/' + runId + '/kill', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: '{{}}'}});
      poll();
    }}
    async function poll(preloaded) {{
      let d = preloaded;
      if (!d) {{
        const res = await fetch('/runs/' + runId);
        if (!res.ok) {{ document.getElementById('app').textContent = '未找到该任务'; return; }}
        d = await res.json();
      }}
      const badge = document.getElementById('stage');
      badge.textContent = (d.current_turn && d.current_turn.label) ? d.current_turn.label : d.stage;
      if (d.stage === 'failed' || d.stage === 'paused') badge.classList.add('err');
      let html = '';
      if (d.current_turn) {{
        const t = d.current_turn;
        const who = (t.waiting_on && t.waiting_on.length) ? t.waiting_on.join('、') : (d.stage === 'completed' ? '—' : '无（推进中）');
        html += `<div class="card turn"><b>本轮轮到：</b><span class="turnname">${{who}}</span> <span class="turnstage">（阶段：${{t.stage}}，进度 ${{d.progress.current_stage_tasks}}）</span></div>`;
      }}
      html += `<div class="card"><b>问题：</b>${{d.question}}<br/><b>参与者：</b>${{(d.participants || []).join(', ') || '等待集结'}} | <b>Merger：</b>${{d.merger_id || '-'}}<br/><b>当前阶段进度：</b>${{d.progress.current_stage_tasks}}`;
      if (d.error) html += `<br/><b style="color:#991b1b">失败原因：</b>${{d.error}}<br/><b>缺席列表：</b>${{(d.absent_agents || []).join(', ')}}`;
      if (d.output_path) html += `<br/><b>Obsidian 归档路径：</b><code>${{d.output_path}}</code>`;
      html += `</div>`;
      if (d.current_blocker) {{
        const b = d.current_blocker;
        const who = b.waiting_on && b.waiting_on.length ? ('等待：' + b.waiting_on.join(', ')) : '无等待 agent（board 自身卡住）';
        html += `<div class="card err"><b>⛔ 当前卡点：</b>${{b.kind}} · ${{who}}<br/>${{b.detail}}</div>`;
      }}
      if (d.stage === 'paused') {{
        html += `<div class="card err"><b>已暂停：</b>${{d.paused_reason || ''}}<br/><button onclick="resumeRun()">恢复 run</button></div>`;
      }}
      if (d.budget) {{
        const active = d.stage !== 'completed' && d.stage !== 'failed';
        html += `<div class="card"><b>预算：</b>耗时 ${{d.budget.elapsed_sec}}s / ${{d.budget.max_wall_sec}}s ｜ tokens ${{d.budget.tokens_used}} / ${{d.budget.max_tokens}}` +
          (active ? ` <button onclick="killRun()" style="margin-left:12px;background:#dc2626">强制终止 run</button>` : '') + `</div>`;
      }}
      if (d.blocked_tasks && d.blocked_tasks.length) {{
        html += `<div class="card err"><b>阻塞任务（红点提醒）</b>` + d.blocked_tasks.map(t =>
          `<div>${{t.agent_id || '-'}} 卡在 ${{t.stage}}${{t.blocked_reason === 'needs_human' ? ' · 需人工接管' : ''}}，已重试 ${{t.retries}} 次（${{t.blocked_reason || ''}}）</div>`).join('') + `</div>`;
      }}
      if (d.final) {{
        html += `<div class="card"><h3>终审成稿（置信度: ${{d.final.confidence}}）</h3><pre>${{d.final.final_answer}}</pre><b>Top2:</b> ${{d.top2_answer_ids.join(', ')}}<br/><b>未决问题:</b> ${{(d.final.unresolved || []).join('；') || '无'}}</div>`;
      }}
      if (d.objections && d.objections.length) {{
        html += `<div class="card"><h3>异议检查</h3>` + d.objections.map(o => `<div><b>${{o.agent_id}}</b> (${{o.agree ? '同意' : '有异议'}}): ${{(o.objections || []).join('；') || '无异议'}}</div>`).join('') + `</div>`;
      }}
      if (d.score_board && Object.keys(d.score_board).length) {{
        html += `<div class="card"><h3>汇总得分榜</h3><pre>${{JSON.stringify(d.score_board, null, 2)}}</pre></div>`;
      }}
      if (d.tasks && d.tasks.length) {{
        html += `<div class="card"><h3>任务队列与租约状态（括号内=现在轮到谁，租约倒计时实时刷新）</h3><pre>${{d.tasks.map(t => `[${{t.stage}}] ${{t.task_id}} | ${{t.status}} | 轮到=${{t.assigned_to || t.preferred_agent_id}} | attempts=${{t.attempts}} | orphaned=${{t.orphaned}} | 租约剩余=<span data-exp="${{t.lease_expires_at || 0}}">${{t.lease_expires_at ? Math.max(0, Math.round(t.lease_expires_at - Date.now() / 1000)) + 's' : '-'}}</span>`).join('\\n')}}</pre></div>`;
      }}
      if (d.answers && d.answers.length) {{
        html += `<div class="card"><h3>各 Agent 答案</h3>` + d.answers.map(a => `<div><b>答案 ${{a.answer_id}}</b> ${{a.agent_id ? '(' + a.agent_id + ')' : '(盲评隐藏中)'}}${{a.hidden ? ' <i style="color:#b45309">（作答阶段正文对所有人隐藏，进入评审后可见；长度 ' + a.content_len + ' 字）</i>' : ''}}${{a.hidden ? '' : `<pre>${{a.content}}</pre>`}}</div>`).join('') + `</div>`;
      }}
      document.getElementById('app').innerHTML = html;
      const sig = d.stage + ':' + (d.blocked_tasks || []).length + ':' + (d.paused_reason || '') + ':' + (d.current_blocker ? d.current_blocker.kind : '');
      if (sig !== lastSig && (d.stage === 'paused' || (d.blocked_tasks || []).length || (d.current_blocker && d.current_blocker.kind === 'board_stuck'))) {{ lastSig = sig; beep(); }}
    }}
  </script>
</body>
</html>"""


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)

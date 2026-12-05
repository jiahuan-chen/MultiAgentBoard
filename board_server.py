"""
Task-Queue + Active-Worker Local Whiteboard Controller (FastAPI).
Listens strictly on 127.0.0.1.

The controller NEVER invokes any LLM or spawns mock fillers.
It handles worker registration, heartbeats, quorum checks, task leases,
blind review isolation, score aggregation, and Markdown archiving to Obsidian.

Worker Protocol Endpoints:
  - POST /workers/register   : Register agent_id, role, capabilities
  - POST /workers/heartbeat  : Renew worker heartbeat
  - GET  /workers            : Query online/offline worker registry
  - POST /tasks/claim        : Claim an eligible task with lease
  - POST /tasks/submit       : Submit task result under active lease (optional idempotency_key)
  - POST /tasks/renew        : Renew an active lease (unlimited, extends by task_lease_sec)
  - POST /tasks/release      : P0 actively give back a leased task to the pool (no wait for expiry)

Controller & Web Endpoints:
  - GET  /health             : Service health check
  - POST /runs               : Create a discussion run (with required_agents / min_participants)
  - GET  /runs               : List run summaries (optional ?stage= filter)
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

import inspect
import json
import os
import random
import string
import subprocess
import threading
import time
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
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


@dataclass
class TaskItem:
    task_id: str
    run_id: str
    stage: Literal["answering", "reviewing", "merging", "objecting"]
    capability: str  # "answer" | "review" | "merge" | "objection"
    preferred_agent_id: str | None = None
    target_answer_id: str | None = None
    excluded_agent_id: str | None = None  # author agent_id (never review own answer)
    status: Literal["pending", "leased", "completed"] = "pending"
    assigned_to: str | None = None
    lease_id: str | None = None
    lease_expires_at: float | None = None
    attempts: int = 0
    orphaned: bool = False
    pending_since: float = field(default_factory=time.time)
    supplement: bool = False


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
    # P0: append-only 事件流水（只追加不修改），SSE/遥测/审计的共同数据源
    events: list[dict[str, Any]] = field(default_factory=list)
    # P0: submit 幂等键 → 首次响应缓存，重复提交直接回放不重复落库
    idempotency: dict[str, dict[str, Any]] = field(default_factory=dict)


class RegisterWorkerRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    role: str = Field(..., min_length=1)
    capabilities: list[str] = Field(default_factory=lambda: ["answer", "review", "objection"])


class HeartbeatRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)


class ClaimTaskRequest(BaseModel):
    agent_id: str = Field(..., min_length=1)
    run_id: str | None = None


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
    task_lease_sec: float = Field(default=60.0, gt=0)
    rubric: list[str] = Field(default_factory=lambda: ["正确性", "完整性", "可执行性"])


# ---------------------------------------------------------------------------
# FastAPI App & Shared State
# ---------------------------------------------------------------------------

_app_kwargs: dict[str, Any] = {"title": "Multi-Agent Task-Queue Controller", "version": "0.3.0"}
if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
    _app_kwargs["telemetry"] = {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
    }

app = FastAPI(**_app_kwargs)
_LOCK = threading.Lock()
_WORKERS: dict[str, WorkerInfo] = {}
_RUNS: dict[str, BoardRun] = {}

# P0: 全局 worker 生命周期事件（append-only）
_GLOBAL_EVENTS: list[dict[str, Any]] = []
# P3: launcher 拉起的进程表 agent_id -> Popen
_LAUNCHED: dict[str, subprocess.Popen] = {}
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
        wid: w for wid, w in _WORKERS.items() if w.status == "online"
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

    # 2. Release leased tasks whose lease expired OR assignee went offline,
    #    and mark pending tasks orphaned if their preferred worker went offline.
    for run in _RUNS.values():
        if run.stage == "waiting_quorum":
            _evaluate_quorum(run, ts)
            continue
        if run.stage in ("completed", "failed"):
            continue

        for task in run.tasks:
            if task.status == "leased":
                assignee = _WORKERS.get(task.assigned_to or "")
                assignee_offline = assignee is None or assignee.status != "online"
                lease_expired = task.lease_expires_at is not None and ts >= task.lease_expires_at
                if assignee_offline or lease_expired:
                    _ev(run, "lease_released", task=task.task_id, agent=task.assigned_to,
                        reason="offline" if assignee_offline else "expired")
                    task.status = "pending"
                    task.assigned_to = None
                    task.lease_id = None
                    task.lease_expires_at = None
                    task.orphaned = True
                    task.pending_since = ts
            elif task.status == "pending" and task.preferred_agent_id and not task.orphaned:
                pref = _WORKERS.get(task.preferred_agent_id)
                stale_unclaimed = (ts - task.pending_since) > ORPHAN_AFTER_SEC
                if pref is None or pref.status != "online" or stale_unclaimed:
                    task.orphaned = True
                    _ev(run, "orphaned", task=task.task_id, preferred=task.preferred_agent_id)


def _reaper_loop() -> None:
    while True:
        time.sleep(1.0)
        with _LOCK:
            _sweep_expired()


threading.Thread(target=_reaper_loop, daemon=True).start()


def _is_worker_eligible(run: BoardRun, task: TaskItem, worker: WorkerInfo) -> bool:
    if task.status != "pending" or task.stage != run.stage:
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
            t.stage == "answering" and t.status == "leased" and t.assigned_to == worker.agent_id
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
            and t.status == "leased"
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
            t.stage == "objecting" and t.status == "leased" and t.assigned_to == worker.agent_id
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
    if not stage_tasks or any(t.status != "completed" for t in stage_tasks):
        return

    if run.stage == "answering":
        review_tasks: list[TaskItem] = []
        authors = list(dict.fromkeys(a.agent_id for a in run.answers))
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
            authors = list(dict.fromkeys(a.agent_id for a in run.answers))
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
        archive_path = _write_markdown_archive(run)
        run.output_path = str(archive_path)
        run.stage = "completed"
        _ev(run, "archived", path=str(archive_path))


def _serialize_run(run: BoardRun) -> dict[str, Any]:
    hide_authors = run.stage in ("waiting_quorum", "answering", "reviewing")
    answers_view = [
        {
            "answer_id": a.answer_id,
            "agent_id": None if hide_authors else a.agent_id,
            "content": a.content,
            "content_len": len(a.content),
        }
        for a in run.answers
    ]
    current_tasks = [t for t in run.tasks if t.stage == run.stage]
    done_count = sum(1 for t in current_tasks if t.status == "completed")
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
        "progress": {
            "current_stage_tasks": f"{done_count}/{len(current_tasks)}",
            "answers": len(run.answers),
            "reviews": len(run.reviews),
            "merged": run.final is not None,
            "objections": len(run.objections),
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
                "orphaned": t.orphaned,
                "lease_id": t.lease_id,
                "lease_expires_at": t.lease_expires_at,
                "pending_since": t.pending_since,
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
        worker = WorkerInfo(
            agent_id=req.agent_id.strip(),
            role=req.role.strip(),
            capabilities=caps,
            status="online",
            registered_at=now,
            last_heartbeat=now,
        )
        _WORKERS[worker.agent_id] = worker
        _gev("worker_registered", agent=worker.agent_id, capabilities=caps)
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
                "seconds_since_heartbeat": round(now - w.last_heartbeat, 2),
            }
            for w in _WORKERS.values()
        ]
        online_count = sum(1 for w in _WORKERS.values() if w.status == "online")
        return {
            "online_count": online_count,
            "total_count": len(items),
            "heartbeat_ttl_sec": HEARTBEAT_TTL_SEC,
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
                    "supplement_done": r.supplement_done,
                    "output_path": r.output_path,
                }
            )
        return {"count": len(items), "runs": items}


@app.post("/tasks/claim")
def claim_task(req: ClaimTaskRequest) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _sweep_expired(now)
        worker = _WORKERS.get(req.agent_id.strip())
        if not worker or worker.status != "online":
            raise HTTPException(status_code=403, detail="Worker must be registered and online")

        runs = [_RUNS[req.run_id]] if req.run_id and req.run_id in _RUNS else list(_RUNS.values())
        for run in runs:
            if run.stage in ("waiting_quorum", "completed", "failed"):
                continue

            # Prefer tasks specifically assigned to this worker first, then orphaned/reassigned tasks
            ordered_tasks = sorted(
                run.tasks,
                key=lambda t: (0 if t.preferred_agent_id == worker.agent_id else 1),
            )
            for task in ordered_tasks:
                if not _is_worker_eligible(run, task, worker):
                    continue
                task.status = "leased"
                task.assigned_to = worker.agent_id
                task.lease_id = uuid.uuid4().hex[:12]
                task.lease_expires_at = now + run.task_lease_sec
                task.attempts += 1
                _ev(run, "claimed", task=task.task_id, agent=worker.agent_id, lease=task.lease_id)
                return {
                    "has_task": True,
                    "task_id": task.task_id,
                    "lease_id": task.lease_id,
                    "run_id": run.run_id,
                    "stage": task.stage,
                    "lease_expires_at": task.lease_expires_at,
                    "payload": _build_task_payload(run, task),
                }

        return {"has_task": False}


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
        # P0 幂等键：同 key 重复提交回放首次结果（即使任务已完成），不重复落库
        if req.idempotency_key:
            cached = target_run.idempotency.get(req.idempotency_key)
            if cached is not None:
                return cached
        if target_task.status != "leased" or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail="Task is not leased to this worker")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        if target_task.stage != target_run.stage:
            raise HTTPException(status_code=409, detail="Run stage already moved")

        if target_task.stage == "answering":
            content = str(req.payload.get("content", "")).strip()
            if not content:
                raise HTTPException(status_code=400, detail="Missing payload.content")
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
            target_run.reviews.append(
                Review(
                    reviewer_agent_id=worker.agent_id,
                    answer_id=str(target_task.target_answer_id),
                    scores={k: float(v) for k, v in scores.items()},
                    weaknesses=list(req.payload.get("weaknesses", [])),
                    suggestions=list(req.payload.get("suggestions", [])),
                    rank=int(req.payload.get("rank", 1)),
                )
            )

        elif target_task.stage == "merging":
            final_answer = str(req.payload.get("final_answer", "")).strip()
            if not final_answer:
                raise HTTPException(status_code=400, detail="Missing payload.final_answer")
            target_run.final = FinalResult(
                final_answer=final_answer,
                unresolved=list(req.payload.get("unresolved", [])),
                confidence=float(req.payload.get("confidence", 0.0)),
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
        _ev(target_run, "submitted", task=target_task.task_id, agent=worker.agent_id, stage=target_task.stage)
        _advance_stage_if_ready(target_run)
        resp = {
            "ok": True,
            "run_id": target_run.run_id,
            "stage": target_run.stage,
            "output_path": target_run.output_path,
        }
        if req.idempotency_key:
            target_run.idempotency[req.idempotency_key] = resp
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
        if target_task.status != "leased" or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail="Task is not leased to this worker")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        if target_task.lease_expires_at is not None and now >= target_task.lease_expires_at:
            raise HTTPException(status_code=409, detail="Lease already expired")
        extend = req.extend_sec if req.extend_sec is not None else target_run.task_lease_sec
        target_task.lease_expires_at = now + extend
        _ev(target_run, "renewed", task=target_task.task_id, agent=worker.agent_id, lease_expires_at=target_task.lease_expires_at)
        return {
            "ok": True,
            "task_id": target_task.task_id,
            "lease_id": target_task.lease_id,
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
        if target_task.status != "leased" or target_task.assigned_to != worker.agent_id:
            raise HTTPException(status_code=409, detail="Task is not leased to this worker")
        if target_task.lease_id != req.lease_id:
            raise HTTPException(status_code=409, detail="Lease ID mismatch or expired")
        target_task.status = "pending"
        target_task.assigned_to = None
        target_task.lease_id = None
        target_task.lease_expires_at = None
        target_task.orphaned = False
        target_task.pending_since = now
        _ev(target_run, "released", task=target_task.task_id, agent=worker.agent_id)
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
        return {
            "status": "ok",
            "mode": "task_queue_active_workers",
            "host": HOST,
            "port": PORT,
            "inbox_dir": str(INBOX_DIR),
            "online_workers": online_workers,
            "runs_count": len(_RUNS),
        }


@app.get("/runs/{run_id}/events")
def run_events(run_id: str) -> dict[str, Any]:
    """P0: run 的 append-only 事件流水（SSE/遥测/审计的数据源）。"""
    with _LOCK:
        run = _RUNS.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run_id": run_id, "count": len(run.events), "events": list(run.events)}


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
    )
    with _LOCK:
        _sweep_expired(now)
        _RUNS[run.run_id] = run
        _evaluate_quorum(run, now)

    return {
        "run_id": run.run_id,
        "stage": run.stage,
        "participants": run.participants,
        "absent_agents": run.absent_agents,
        "error": run.error,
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
    .online { color: #15803d; font-weight: 600; }
    .offline { color: #991b1b; }
  </style>
</head>
<body>
  <h2>多 Agent 任务队列控制器（仅主动 Worker 参与）</h2>
  <p style="color:#666;font-size:13px;">控制器不调用模型、绝不用 mock 补位；归档目录：<code>""" + str(INBOX_DIR) + """</code></p>
  <div class="box">
    <b>当前登记 Worker 名单：</b>
    <div id="workers">加载中...</div>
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
    <div>
      <label>任务租约（秒）</label>
      <input id="task_lease_sec" type="number" value="120" min="5" />
    </div>
  </div>
  <label>合并 Agent ID（留空则自动匹配在线 merge 能力 Worker；2答题+1合并=3个Worker）</label>
  <input id="merger_id" value="" placeholder="留空自动匹配具备 merge 能力的在线 Worker" />
  <button id="submitBtn" onclick="submitRun()">发起讨论</button>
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
        `<span class="${w.status === 'online' ? 'online' : 'offline'}">[${w.status}] ${w.agent_id} (${w.role}: ${w.capabilities.join(',')})</span>`
      ).join(' | ');
    }
    loadWorkers();
    setInterval(loadWorkers, 2500);

    async function submitRun() {
      const btn = document.getElementById('submitBtn');
      btn.disabled = true;
      btn.textContent = '提交中...';
      const payload = {
        question: document.getElementById('question').value,
        required_agents: document.getElementById('required_agents').value.split(',').map(s => s.trim()).filter(Boolean),
        min_participants: parseInt(document.getElementById('min_participants').value, 10),
        quorum_timeout_sec: parseFloat(document.getElementById('quorum_timeout_sec').value),
        task_lease_sec: parseFloat(document.getElementById('task_lease_sec').value),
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
    .err {{ background: #fee2e2; color: #991b1b; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #fff; padding: 10px; border-radius: 6px; border: 1px solid #eee; }}
  </style>
</head>
<body>
  <p><a href="/">← 返回发起新讨论</a></p>
  <h2>Run: <code>{run_id}</code> <span id="stage" class="badge">加载中...</span></h2>
  <div id="app">正在加载...</div>
  <script>
    const runId = {json.dumps(run_id)};
    async function poll() {{
      const res = await fetch('/runs/' + runId);
      if (!res.ok) {{ document.getElementById('app').textContent = '未找到该任务'; return; }}
      const d = await res.json();
      const badge = document.getElementById('stage');
      badge.textContent = d.stage;
      if (d.stage === 'failed') badge.classList.add('err');
      let html = `<div class="card"><b>问题：</b>${{d.question}}<br/><b>参与者：</b>${{(d.participants || []).join(', ') || '等待集结'}} | <b>Merger：</b>${{d.merger_id || '-'}}<br/><b>当前阶段进度：</b>${{d.progress.current_stage_tasks}}`;
      if (d.error) html += `<br/><b style="color:#991b1b">失败原因：</b>${{d.error}}<br/><b>缺席列表：</b>${{(d.absent_agents || []).join(', ')}}`;
      if (d.output_path) html += `<br/><b>Obsidian 归档路径：</b><code>${{d.output_path}}</code>`;
      html += `</div>`;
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
        html += `<div class="card"><h3>任务队列与租约状态</h3><pre>${{d.tasks.map(t => `[${{t.stage}}] ${{t.task_id}} | ${{t.status}} | pref=${{t.preferred_agent_id}} | assigned=${{t.assigned_to}} | attempts=${{t.attempts}} | orphaned=${{t.orphaned}}`).join('\\n')}}</pre></div>`;
      }}
      if (d.answers && d.answers.length) {{
        html += `<div class="card"><h3>各 Agent 答案</h3>` + d.answers.map(a => `<div><b>答案 ${{a.answer_id}}</b> ${{a.agent_id ? '(' + a.agent_id + ')' : '(盲评隐藏中)'}}<pre>${{a.content}}</pre></div>`).join('') + `</div>`;
      }}
      document.getElementById('app').innerHTML = html;
      if (d.stage !== 'completed' && d.stage !== 'failed') setTimeout(poll, 1000);
    }}
    poll();
  </script>
</body>
</html>"""


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)

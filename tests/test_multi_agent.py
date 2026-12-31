"""多 Agent 任务队列回归测试（可移植版）。

由 Antigravity scratch/verify_task_queue.py 整理而来，豆包扩展四项新特性：
条件补轮、被动 Worker 孤儿化、租约续期、run 列表接口。

边界约束：所有临时产物（测试 inbox）落在项目内 .test_tmp/，测试结束清理，不出文件夹。
端口走 TEST_BOARD_PORT（默认 8766），绝不占用生产 8765 / 真实 inbox。

运行：python tests/test_multi_agent.py
"""
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.getenv("TEST_BOARD_PORT", "8766"))
BASE = f"http://127.0.0.1:{PORT}"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def req_json(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method=method,
    )
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def register(aid: str, caps: list[str]) -> None:
    req_json("POST", "/workers/register", {"agent_id": aid, "role": aid, "capabilities": caps})


def answer(run_id: str, aid: str, content: str) -> dict:
    _, c = req_json("POST", "/tasks/claim", {"agent_id": aid, "run_id": run_id})
    assert c["has_task"] and c["stage"] == "answering", c
    _, s = req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"content": content}})
    return s


def review(run_id: str, aid: str, score: float) -> dict:
    _, c = req_json("POST", "/tasks/claim", {"agent_id": aid, "run_id": run_id})
    assert c["has_task"] and c["stage"] == "reviewing", c
    assert "agent_id" not in c["payload"], "author leaked"
    scores = {dim: score for dim in ("正确性", "完整性", "可执行性")}
    _, s = req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"scores": scores, "weaknesses": [], "suggestions": [], "rank": 1}})
    return s


def merge(run_id: str, aid: str, confidence: float, unresolved: list[str]) -> dict:
    _, c = req_json("POST", "/tasks/claim", {"agent_id": aid, "run_id": run_id})
    assert c["has_task"] and c["stage"] == "merging", c
    _, s = req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"final_answer": "终稿", "unresolved": unresolved, "confidence": confidence}})
    return s


def object_all(run_id: str, aids: list[str]) -> None:
    for aid in aids:
        _, c = req_json("POST", "/tasks/claim", {"agent_id": aid, "run_id": run_id})
        assert c["has_task"] and c["stage"] == "objecting", c
        req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"agree": True, "objections": [], "suggestions": []}})


def wait_stage(run_id: str, stage: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        _, st = req_json("GET", f"/runs/{run_id}")
        last = st
        if st.get("stage") == stage or st.get("stage") in ("failed", "completed"):
            return st
        time.sleep(0.5)
    return last


def main() -> None:
    tmp_root = PROJECT_ROOT / ".test_tmp"
    inbox = tmp_root / f"inbox_{uuid.uuid4().hex[:8]}"
    inbox.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HEARTBEAT_TTL_SEC"] = "30.0"
    env["ACK_TIMEOUT_SEC"] = "1.5"          # v0.4 加速 ACK 超时
    env["EXEC_TIMEOUT_ANSWERING"] = "3.0"   # v0.4 加速执行超时
    env["EXEC_TIMEOUT_REVIEWING"] = "3.0"
    env["EXEC_TIMEOUT_MERGING"] = "3.0"
    env["EXEC_TIMEOUT_OBJECTING"] = "3.0"
    env["DESKTOP_NOTIFY"] = "0"             # 测试不弹桌面通知
    env["BOARD_PORT"] = str(PORT)
    env["OBSIDIAN_INBOX_DIR"] = str(inbox)
    env["ORPHAN_AFTER_SEC"] = "2.0"  # 加速孤儿化测试
    env["QUARANTINE_SEC"] = "3.0"     # 加速隔离到期清理测试
    env["MAX_TASK_RETRIES"] = "2"    # 测试沿用 2 次重试断言；生产默认 1
    # P3: 测试用静态注册表（落 .test_tmp，不出文件夹）
    reg_path = tmp_root / "registry.json"
    reg_path.write_text(json.dumps([{
        "agent_id": "reg_mock",
        "role": "registry launch test",
        "capabilities": ["answer", "review", "objection"],
        "launch_cmd": [sys.executable, str(PROJECT_ROOT / "agent_worker.py"),
                       "--server", BASE, "--agent-id", "reg_mock", "--mock",
                       "--interval", "0.3", "--heartbeat", "2.0"],
        "cwd": str(PROJECT_ROOT),
        "health_probe": None,
        "pid": None,
    }]), encoding="utf-8")
    env["WORKER_REGISTRY"] = str(reg_path)
    env["BRIDGE_TOKEN"] = "test-token"  # v0.6.0 P2 控制面共享令牌

    server = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "board_server.py")],
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        env=env,
    )
    worker_proc = None
    bridges: list[subprocess.Popen] = []
    try:
        for _ in range(25):
            try:
                code, health = req_json("GET", "/health")
                if code == 200:
                    print("HEALTH:", health)
                    break
            except Exception:
                time.sleep(0.3)
        else:
            raise AssertionError("Server failed to start")

        # 1. quorum 超时 + absent_agents（控制器无 mock 补位）
        register("only_one", ["answer"])
        _, qrun = req_json("POST", "/runs", {
            "question": "quorum timeout check",
            "required_agents": ["only_one", "missing_expert"],
            "min_participants": 3, "merger_id": "missing_merger", "quorum_timeout_sec": 1.2,
        })
        assert qrun["stage"] == "waiting_quorum", qrun
        time.sleep(1.5)
        _, qstatus = req_json("GET", f"/runs/{qrun['run_id']}")
        print("QUORUM_TIMEOUT_TEST:", qstatus["stage"], qstatus["absent_agents"])
        assert qstatus["stage"] == "failed", qstatus
        assert "missing_expert" in qstatus["absent_agents"]
        assert "missing_merger" in qstatus["absent_agents"]

        # 2. 租约过期重分配 + 过期租约拒绝 + 续期 + 盲评隔离
        for aid in ("w1", "w2", "w3", "w_backup"):
            register(aid, ["answer", "review", "objection"])
        register("m1", ["merge"])
        _, lrun = req_json("POST", "/runs", {
            "question": "lease reassignment test",
            "required_agents": ["w1", "w2", "w3"], "min_participants": 3,
            "merger_id": "m1", "quorum_timeout_sec": 5.0, "task_lease_sec": 1.5,
        })
        assert lrun["stage"] == "answering", lrun
        lrun_id = lrun["run_id"]
        _, c1 = req_json("POST", "/tasks/claim", {"agent_id": "w1", "run_id": lrun_id})
        assert c1["has_task"] and c1["stage"] == "answering"
        stale_task_id, stale_lease_id = c1["task_id"], c1["lease_id"]
        time.sleep(1.8)
        for aid in ("w2", "w3", "w_backup", "m1"):
            req_json("POST", "/workers/heartbeat", {"agent_id": aid})
        _, cb = req_json("POST", "/tasks/claim", {"agent_id": "w_backup", "run_id": lrun_id})
        assert cb["has_task"] and cb["task_id"] == stale_task_id, cb
        assert cb["lease_id"] != stale_lease_id
        print("LEASE_REASSIGNED_TO_BACKUP: YES")

        # 续期：有效租约可延长，过期租约被拒
        _, ren = req_json("POST", "/tasks/renew", {"agent_id": "w_backup", "task_id": cb["task_id"], "lease_id": cb["lease_id"], "extend_sec": 50.0})
        assert ren["ok"] and ren["lease_expires_at"] > cb["lease_expires_at"], ren
        print("LEASE_RENEW_EXTENDED: YES")
        stale_code, _ = req_json("POST", "/tasks/renew", {"agent_id": "w1", "task_id": stale_task_id, "lease_id": stale_lease_id})
        assert stale_code in (403, 409), stale_code
        stale_code, _ = req_json("POST", "/tasks/submit", {"agent_id": "w1", "task_id": stale_task_id, "lease_id": stale_lease_id, "payload": {"content": "stale"}})
        assert stale_code in (403, 409), stale_code
        print("STALE_LEASE_REJECTED:", stale_code)

        req_json("POST", "/tasks/submit", {"agent_id": "w_backup", "task_id": cb["task_id"], "lease_id": cb["lease_id"], "payload": {"content": "ans backup"}})
        for aid in ("w2", "w3"):
            _, c = req_json("POST", "/tasks/claim", {"agent_id": aid, "run_id": lrun_id})
            req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"content": f"answer from {aid}"}})
        _, rev_run = req_json("GET", f"/runs/{lrun_id}")
        assert rev_run["stage"] == "reviewing", rev_run
        assert all(a["agent_id"] is None for a in rev_run["answers"]), "Author leaked!"
        print("BLIND_REVIEW_ISOLATION: YES")

        # 3. 条件补轮：Top2 绝对分差 0.2 < 0.5 → 触发补轮（最多1轮）
        for aid in ("s1", "s2"):
            register(aid, ["answer", "review", "objection"])
        register("sm", ["merge"])
        _, srun = req_json("POST", "/runs", {
            "question": "supplement trigger test",
            "required_agents": ["s1", "s2"], "min_participants": 2,
            "merger_id": "sm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        sid = srun["run_id"]
        answer(sid, "s1", "answer from s1")
        answer(sid, "s2", "answer from s2")
        review(sid, "s1", 8.2)  # 评 s2 的答案
        review(sid, "s2", 8.0)  # 评 s1 的答案 → 分差 0.2
        merge(sid, "sm", 0.9, ["争议点X"])
        _, after = req_json("GET", f"/runs/{sid}")
        assert after["stage"] == "answering" and after["supplement_done"], after
        print("SUPPLEMENT_TRIGGERED: YES (gap=0.2<0.5)")
        # 补轮作答 payload 应含 unresolved
        _, sc = req_json("POST", "/tasks/claim", {"agent_id": "s1", "run_id": sid})
        assert sc["has_task"] and "争议点X" in sc["payload"]["question"], sc
        req_json("POST", "/tasks/submit", {"agent_id": "s1", "task_id": sc["task_id"], "lease_id": sc["lease_id"], "payload": {"content": "supplement s1"}})
        answer(sid, "s2", "supplement s2")
        review(sid, "s1", 8.6)
        review(sid, "s2", 8.5)
        merge(sid, "sm", 0.95, [])
        _, after2 = req_json("GET", f"/runs/{sid}")
        assert after2["stage"] == "objecting", after2  # 补轮已完成，不再二次补轮
        assert len(after2["answers"]) == 4, after2
        object_all(sid, ["s1", "s2"])
        _, sdone = req_json("GET", f"/runs/{sid}")
        assert sdone["stage"] == "completed" and sdone["output_path"], sdone
        print("SUPPLEMENT_ROUND_COMPLETED: YES (answers=4, max1round)")

        # 4. 被动 Worker 孤儿化：idle_merger 在线但不领，2s 后 om_backup 接手
        for aid in ("o1", "o2"):
            register(aid, ["answer", "review", "objection"])
        register("idle_merger", ["merge"])
        register("om_backup", ["merge"])
        _, orun = req_json("POST", "/runs", {
            "question": "orphan test",
            "required_agents": ["o1", "o2"], "min_participants": 2,
            "merger_id": "idle_merger", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        oid = orun["run_id"]
        answer(oid, "o1", "answer from o1")
        answer(oid, "o2", "answer from o2")
        review(oid, "o1", 9.0)
        review(oid, "o2", 6.0)  # 分差 3 ≥0.5，不触发补轮
        time.sleep(2.5)  # 超过 ORPHAN_AFTER_SEC=2.0
        _, oc = req_json("POST", "/tasks/claim", {"agent_id": "om_backup", "run_id": oid})
        assert oc["has_task"] and oc["stage"] == "merging", oc
        print("ORPHANED_MERGE_CLAIMED_BY_BACKUP: YES")
        req_json("POST", "/tasks/submit", {"agent_id": "om_backup", "task_id": oc["task_id"], "lease_id": oc["lease_id"], "payload": {"final_answer": "终稿", "unresolved": [], "confidence": 0.9}})
        object_all(oid, ["o1", "o2"])
        _, odone = req_json("GET", f"/runs/{oid}")
        assert odone["stage"] == "completed", odone
        merge_task = next(t for t in odone["tasks"] if t["stage"] == "merging")
        assert merge_task["orphaned"], merge_task
        print("ORPHAN_FLAG_RECORDED: YES")

        # 5. GET /runs 列表与过滤
        _, allruns = req_json("GET", "/runs")
        ids = {r["run_id"] for r in allruns["runs"]}
        assert {lrun_id, sid, oid}.issubset(ids), allruns
        _, completed = req_json("GET", "/runs?stage=completed")
        assert all(r["stage"] == "completed" for r in completed["runs"])
        assert {sid, oid}.issubset({r["run_id"] for r in completed["runs"]})
        print("RUNS_LIST_AND_FILTER: YES (total=%d, completed=%d)" % (allruns["count"], completed["count"]))

        # 5.5 v0.4：ACK 生命周期 / 超时重试 / 阻塞通知 / 必到暂停 / 恢复 / 隔离
        for aid in ("v1", "v2"):
            register(aid, ["answer", "review", "objection"])
        register("vm", ["merge"])
        _, vrun = req_json("POST", "/runs", {
            "question": "v0.4 ack / supervisor / blocked test",
            "required_agents": ["v1", "v2"], "min_participants": 2,
            "merger_id": "vm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        vid = vrun["run_id"]
        _, vc = req_json("POST", "/tasks/claim", {"agent_id": "v1", "run_id": vid})
        assert vc["has_task"] and vc["status"] == "awaiting_ack", vc
        _, vack = req_json("POST", "/tasks/ack", {"agent_id": "v1", "task_id": vc["task_id"], "lease_id": vc["lease_id"]})
        assert vack["ok"] and vack["status"] == "running", vack
        _, vsub = req_json("POST", "/tasks/submit", {"agent_id": "v1", "task_id": vc["task_id"], "lease_id": vc["lease_id"], "payload": {"content": "v1 answer text"}})
        assert vsub["ok"], vsub
        print("V04_ACK_LIFECYCLE: YES (awaiting_ack -> running -> completed)")
        _, vt = req_json("GET", f"/runs/{vid}")
        assert vt["current_turn"]["waiting_on"], vt.get("current_turn")
        assert vt["current_turn"]["label"].startswith("answering（"), vt.get("current_turn")
        print("V042_CURRENT_TURN:", vt["current_turn"]["label"])

        # v2 每次领取都 ACK 但仍执行超时 3 次 → blocked；ACK 不能清零失败计数
        _, c2 = req_json("POST", "/tasks/claim", {"agent_id": "v2", "run_id": vid})
        assert c2["has_task"], c2
        req_json("POST", "/tasks/ack", {"agent_id": "v2", "task_id": c2["task_id"], "lease_id": c2["lease_id"]})
        time.sleep(4.5)  # 执行超时
        _, c3 = req_json("POST", "/tasks/claim", {"agent_id": "v2", "run_id": vid})
        assert c3["has_task"] and c3["attempts"] == 2, c3
        _, a3 = req_json("POST", "/tasks/ack", {"agent_id": "v2", "task_id": c3["task_id"], "lease_id": c3["lease_id"]})
        assert a3["ok"] and a3["status"] == "running", a3
        time.sleep(3.0)  # 已 ACK 仍执行超时 → 重试 #2，失败计数继续累计
        _, c4 = req_json("POST", "/tasks/claim", {"agent_id": "v2", "run_id": vid})
        assert c4["has_task"] and c4["attempts"] == 3, c4
        _, a4 = req_json("POST", "/tasks/ack", {"agent_id": "v2", "task_id": c4["task_id"], "lease_id": c4["lease_id"]})
        assert a4["ok"] and a4["status"] == "running", a4
        time.sleep(3.0)  # 再次 ACK 后仍超时 → 重试耗尽 → blocked + 隔离
        _, vr = req_json("GET", f"/runs/{vid}")
        blocked = [t for t in vr["tasks"] if t["status"] == "blocked"]
        assert blocked, vr
        assert vr["stage"] == "paused", vr
        assert "v2" in (vr["paused_reason"] or ""), vr
        print("V04_BLOCKED_AND_PAUSED:", vr["progress"], "|", vr["paused_reason"])

        _, ntf = req_json("GET", "/notifications?unacked_only=true")
        assert ntf["unacked"] >= 1, ntf
        n0 = ntf["items"][-1]
        assert n0["agent_id"] == "v2" and n0["stage"] == "answering" and n0["retries"] == 2, ntf
        assert n0.get("level") == 2 and n0.get("needs_human") is False, n0  # 常驻桥重试耗尽 = level 2
        print("V04_NOTIFICATION:", n0["message"])

        _, wl = req_json("GET", "/workers")
        v2w = next(w for w in wl["workers"] if w["agent_id"] == "v2")
        assert v2w["ready"] is False and v2w["quarantined_until"], v2w
        assert v2w["fail_streak"] == 3, v2w
        _, qc = req_json("POST", "/tasks/claim", {"agent_id": "v2", "run_id": vid})
        assert qc.get("reason") == "quarantined", qc
        print("V04_QUARANTINE: YES (fail_streak=%s, ACK did not reset failures)" % v2w["fail_streak"])
        # 重新注册不能用来洗掉服务端隔离与失败计数。
        register("v2", ["answer", "review", "objection"])
        _, wl_re = req_json("GET", "/workers")
        v2_re = next(w for w in wl_re["workers"] if w["agent_id"] == "v2")
        assert v2_re["ready"] is False and v2_re["quarantined_until"] and v2_re["fail_streak"] == 3, v2_re
        _, qc_re = req_json("POST", "/tasks/claim", {"agent_id": "v2", "run_id": vid})
        assert qc_re.get("reason") == "quarantined", qc_re
        print("V04_REQUARANTINE_RE_REGISTER: YES (re-register kept isolation and fail_streak=3)")
        time.sleep(3.2)  # 隔离到期：应自动清理过期时间戳，而不是继续显示“隔离中”
        _, wl_expired = req_json("GET", "/workers")
        v2_expired = next(w for w in wl_expired["workers"] if w["agent_id"] == "v2")
        assert v2_expired["ready"] is True and v2_expired["quarantined_until"] is None, v2_expired
        print("V04_QUARANTINE_EXPIRED_CLEARED: YES (ready=true, stale quarantined_until cleared)")

        # 恢复：blocked 任务重置可重试，隔离解除
        _, rs = req_json("POST", f"/runs/{vid}/resume")
        assert rs["ok"] and rs["stage"] == "answering", rs
        _, vres = req_json("GET", f"/runs/{vid}")
        assert not [t for t in vres["tasks"] if t["status"] == "blocked"], vres
        _, wl2 = req_json("GET", "/workers")
        v2b = next(w for w in wl2["workers"] if w["agent_id"] == "v2")
        assert v2b["ready"] is True, v2b
        print("V04_RESUME: YES")

        # v0.4.3 通知自动消解：把 v2 的任务做完，之前那条 needs_human 通知应自动 ack
        _, rc2 = req_json("POST", "/tasks/claim", {"agent_id": "v2", "run_id": vid})
        assert rc2["has_task"], rc2
        req_json("POST", "/tasks/ack", {"agent_id": "v2", "task_id": rc2["task_id"], "lease_id": rc2["lease_id"]})
        req_json("POST", "/tasks/submit", {"agent_id": "v2", "task_id": rc2["task_id"], "lease_id": rc2["lease_id"], "payload": {"content": "v2 answer done"}})
        _, ntf2 = req_json("GET", "/notifications")
        assert all(n["acked"] for n in ntf2["items"] if n["agent_id"] == "v2"), ntf2
        print("V043_NOTIFICATION_AUTO_ACKED: YES")

        # 5.7 v0.4.3：作答期隐藏正文 / 置信度上限 / require_unattended 准入
        for aid in ("q1", "q2"):
            register(aid, ["answer", "review", "objection"])
        register("qm", ["merge"])
        _, qrun = req_json("POST", "/runs", {
            "question": "v043 hidden + confidence cap",
            "required_agents": ["q1", "q2"], "min_participants": 2,
            "merger_id": "qm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        qid = qrun["run_id"]
        answer(qid, "q1", "q1 的答案内容（足够长）")
        _, qr1 = req_json("GET", f"/runs/{qid}")
        a0 = qr1["answers"][0]
        assert a0["hidden"] is True and a0["content"] is None and a0["content_len"] > 0, a0
        print("V043_ANSWERING_CONTENT_HIDDEN: YES (len=%d)" % a0["content_len"])
        answer(qid, "q2", "q2 的答案内容（足够长）")
        review(qid, "q1", 8.0)
        review(qid, "q2", 9.0)
        _, qr2 = req_json("GET", f"/runs/{qid}")
        assert qr2["stage"] == "merging", qr2
        assert all(a["content"] for a in qr2["answers"]), qr2["answers"]
        print("V043_REVIEW_CONTENT_VISIBLE: YES")
        _, ms = req_json("POST", "/tasks/claim", {"agent_id": "qm", "run_id": qid})
        assert ms["has_task"] and ms["stage"] == "merging", ms
        _, msub = req_json("POST", "/tasks/submit", {
            "agent_id": "qm", "task_id": ms["task_id"], "lease_id": ms["lease_id"],
            "payload": {"final_answer": "终稿", "unresolved": ["a"], "confidence": 0.99},
        })
        assert msub["ok"], msub
        _, qr3 = req_json("GET", f"/runs/{qid}")
        assert abs(qr3["final"]["confidence"] - 0.80) < 1e-6, qr3["final"]
        assert qr3["stage"] == "objecting", qr3  # 未因 conf 触发补轮（0.80 不低于阈值）
        print("V043_CONFIDENCE_CAPPED: 0.99 -> %.2f" % qr3["final"]["confidence"])
        object_all(qid, ["q1", "q2"])

        # require_unattended=true 必须拒绝 human_in_loop
        register("hu1", ["answer", "review", "objection"])
        req_json("POST", "/workers/hu1/mode", {"execution_mode": "human_in_loop"})
        register("ru1", ["answer", "review", "objection"])
        register("rum", ["merge"])
        _, ur = req_json("POST", "/runs", {
            "question": "unattended gate test",
            "required_agents": ["hu1", "ru1"], "min_participants": 2,
            "merger_id": "rum", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
            "require_unattended": True,
        })
        assert ur["stage"] == "failed", ur
        assert "human_in_loop" in (ur.get("error") or ""), ur
        print("V043_UNATTENDED_GATE: YES ->", (ur["error"] or "")[:70])

        # 5.8 v0.4.4：质量闸门 / rank 可选 / 预算暂停 / kill switch
        for aid in ("g1", "g2"):
            register(aid, ["answer", "review", "objection"])
        register("gm", ["merge"])
        _, grun = req_json("POST", "/runs", {
            "question": "v044 quality gate",
            "required_agents": ["g1", "g2"], "min_participants": 2,
            "merger_id": "gm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        gid = grun["run_id"]
        _, gc = req_json("POST", "/tasks/claim", {"agent_id": "g1", "run_id": gid})
        short_code, short_body = req_json("POST", "/tasks/submit", {
            "agent_id": "g1", "task_id": gc["task_id"], "lease_id": gc["lease_id"],
            "payload": {"content": "太短"},
        })
        assert short_code == 422 and "质量闸门" in json.dumps(short_body, ensure_ascii=False), (short_code, short_body)
        ok_code, _ = req_json("POST", "/tasks/submit", {
            "agent_id": "g1", "task_id": gc["task_id"], "lease_id": gc["lease_id"],
            "payload": {"content": "这是 g1 的合格答案，长度足够。"},
        })
        assert ok_code == 200, ok_code
        _, gc2 = req_json("POST", "/tasks/claim", {"agent_id": "g2", "run_id": gid})
        dup_code, dup_body = req_json("POST", "/tasks/submit", {
            "agent_id": "g2", "task_id": gc2["task_id"], "lease_id": gc2["lease_id"],
            "payload": {"content": "这是 g1 的合格答案，长度足够。"},
        })
        assert dup_code == 422 and "重复" in json.dumps(dup_body, ensure_ascii=False), (dup_code, dup_body)
        req_json("POST", "/tasks/submit", {
            "agent_id": "g2", "task_id": gc2["task_id"], "lease_id": gc2["lease_id"],
            "payload": {"content": "这是 g2 的另一份合格答案。"},
        })
        print("V044_QUALITY_GATE: YES (short/duplicate rejected)")

        # rank 可选：不传 rank 也能交卷，记为 0
        _, rc_ = req_json("POST", "/tasks/claim", {"agent_id": "g1", "run_id": gid})
        assert rc_["has_task"] and rc_["stage"] == "reviewing", rc_
        _, rsub = req_json("POST", "/tasks/submit", {
            "agent_id": "g1", "task_id": rc_["task_id"], "lease_id": rc_["lease_id"],
            "payload": {"scores": {"正确性": 8, "完整性": 8, "可执行性": 8}, "weaknesses": [], "suggestions": []},
        })
        assert rsub["ok"], rsub
        _, gr = req_json("GET", f"/runs/{gid}")
        assert any(r["rank"] == 0 for r in gr["reviews"]), gr["reviews"]
        print("V044_RANK_OPTIONAL: YES (rank=0 recorded)")

        # 预算：max_wall_sec=1 的 run 会被自动暂停 + 预算通知
        _, brun = req_json("POST", "/runs", {
            "question": "v044 budget pause",
            "required_agents": ["g1", "g2"], "min_participants": 2,
            "merger_id": "gm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
            "max_wall_sec": 1.0,
        })
        bid = brun["run_id"]
        time.sleep(1.8)
        _, bst = req_json("GET", f"/runs/{bid}")
        assert bst["stage"] == "paused" and "预算" in (bst["paused_reason"] or ""), bst
        _, bntf = req_json("GET", "/notifications")
        assert any(n["kind"] == "budget" for n in bntf["items"]), bntf
        print("V044_BUDGET_PAUSE: YES ->", (bst["paused_reason"] or "")[:48])

        # kill switch
        _, krun = req_json("POST", "/runs", {
            "question": "v044 kill switch",
            "required_agents": ["g1", "g2"], "min_participants": 2,
            "merger_id": "gm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        kid = krun["run_id"]
        _, kres = req_json("POST", f"/runs/{kid}/kill", {"reason": "test kill"})
        assert kres["ok"] and kres["stage"] == "failed", kres
        _, kst = req_json("GET", f"/runs/{kid}")
        assert "killed" in (kst["error"] or ""), kst
        assert all(t["status"] in ("dropped", "completed") for t in kst["tasks"]), kst["tasks"]
        print("V044_KILL_SWITCH: YES")

        # 5.9 v0.6.0 P2：worker 控制面（bridge 指令 / 回执签名 / 审计 / 拒绝非 loopback）
        bridge1 = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "examples" / "control_bridge.py"),
             "--port", "8977", "--agent-id", "bw1",
             "--state", str(tmp_root / "bridge1.json"), "--token", "test-token"],
            cwd=str(PROJECT_ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        bridges.append(bridge1)
        for _ in range(25):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8977/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        register("bw1", ["answer", "review", "objection"])
        req_json("POST", "/workers/bw1/mode", {"execution_mode": "resident_bridge", "bridge_url": "http://127.0.0.1:8977"})
        ccode, cmd = req_json("POST", "/workers/bw1/command", {"cmd": "pause_claiming"})
        assert ccode == 200 and cmd["ok"] and cmd["receipt"].get("sig"), (ccode, cmd)
        with urllib.request.urlopen("http://127.0.0.1:8977/health", timeout=2) as r:
            health = json.loads(r.read().decode())
        assert health["paused"] is True, health
        _, audit = req_json("GET", "/workers/bw1/commands")
        assert audit["count"] >= 1 and audit["commands"][-1]["cmd"] == "pause_claiming", audit
        badcmd_code, _ = req_json("POST", "/workers/bw1/command", {"cmd": "rm -rf"})
        assert badcmd_code == 400, badcmd_code
        register("bw_nobridge", ["answer"])
        nb_code, _ = req_json("POST", "/workers/bw_nobridge/command", {"cmd": "pause_claiming"})
        assert nb_code == 409, nb_code
        register("bw_bad", ["answer"])
        req_json("POST", "/workers/bw_bad/mode", {"execution_mode": "resident_bridge", "bridge_url": "http://10.1.2.3:9"})
        badurl_code, _ = req_json("POST", "/workers/bw_bad/command", {"cmd": "status"})
        assert badurl_code == 409, badurl_code
        print("V060_CONTROL_PLANE: YES (pause applied, receipt signed, audit, non-loopback rejected)")

        # 5.10 v0.6.1：回执签名必填 / cmd_id 幂等 / bridge 健康投影 / 构建自证
        _, health2 = req_json("GET", "/health")
        assert len(health2.get("build", "")) == 12, health2
        print("V061_BUILD_HASH:", health2["build"])

        class _UnsignedHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({"ok": True, "agent_id": "bw_unsigned", "cmd": "status", "applied_at": time.time()}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        unsigned = http.server.ThreadingHTTPServer(("127.0.0.1", 8981), _UnsignedHandler)
        threading.Thread(target=unsigned.serve_forever, daemon=True).start()
        register("bw_unsigned", ["answer"])
        req_json("POST", "/workers/bw_unsigned/mode", {"execution_mode": "resident_bridge", "bridge_url": "http://127.0.0.1:8981"})
        uns_code, uns_body = req_json("POST", "/workers/bw_unsigned/command", {"cmd": "status"})
        assert uns_code == 502 and "signature" in json.dumps(uns_body, ensure_ascii=False), (uns_code, uns_body)
        print("V061_SIGNATURE_REQUIRED: YES")

        bridge2 = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "examples" / "control_bridge.py"),
             "--port", "8978", "--agent-id", "bw2",
             "--state", str(tmp_root / "bridge2.json"), "--token", "test-token"],
            cwd=str(PROJECT_ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        bridges.append(bridge2)
        for _ in range(25):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8978/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        register("bw2", ["answer"])
        req_json("POST", "/workers/bw2/mode", {"execution_mode": "resident_bridge", "bridge_url": "http://127.0.0.1:8978"})
        same_id = "fixed-" + uuid.uuid4().hex[:6]
        c1, r1 = req_json("POST", "/workers/bw2/command", {"cmd": "reclaim", "cmd_id": same_id})
        c2, r2 = req_json("POST", "/workers/bw2/command", {"cmd": "reclaim", "cmd_id": same_id})
        assert c1 == 200 and c2 == 200 and r1["cmd_id"] == r2["cmd_id"], (r1, r2)
        with urllib.request.urlopen("http://127.0.0.1:8978/status", timeout=2) as r:
            bstate = json.loads(r.read().decode())
        assert bstate["state"]["reclaim_seq"] == 1, bstate
        print("V061_CMD_IDEMPOTENT: YES (reclaim_seq=1)")
        # cmd_id 必须按 Worker 隔离；否则另一 Worker 复用同 id 只会拿到上面的缓存响应。
        cc1, rr1 = req_json("POST", "/workers/bw1/command", {"cmd": "reclaim", "cmd_id": same_id})
        assert cc1 == 200 and rr1["ok"] and rr1["agent_id"] == "bw1" and rr1["cmd_id"] == same_id, (cc1, rr1)
        with urllib.request.urlopen("http://127.0.0.1:8977/status", timeout=2) as r:
            bstate1 = json.loads(r.read().decode())
        assert bstate1["state"]["reclaim_seq"] == 1, bstate1
        conflict_code, _ = req_json("POST", "/workers/bw2/command", {"cmd": "pause_claiming", "cmd_id": same_id})
        assert conflict_code == 409, conflict_code
        print("V061_CMD_ID_SCOPED: YES (cmd_id scoped by worker; same cmd_id with different cmd -> 409)")

        req_json("POST", "/workers/bw2/command", {"cmd": "offline"})
        deadline = time.time() + 12
        w2 = {}
        while time.time() < deadline:
            _, wl = req_json("GET", "/workers")
            w2 = next(w for w in wl["workers"] if w["agent_id"] == "bw2")
            if w2.get("ready") is False:
                break
            time.sleep(0.5)
        assert w2.get("ready") is False, w2
        req_json("POST", "/workers/bw2/command", {"cmd": "resume_claiming"})
        deadline = time.time() + 12
        while time.time() < deadline:
            _, wl = req_json("GET", "/workers")
            w2 = next(w for w in wl["workers"] if w["agent_id"] == "bw2")
            if w2.get("ready") is True:
                break
            time.sleep(0.5)
        assert w2.get("ready") is True, w2
        print("V061_BRIDGE_READY_PROJECTION: YES")
        # 探测失败（bridge 已停）必须保留上次 bridge_ready=False，不能把暂停 Worker 放回 ready 池。
        deadline = time.time() + 12
        w1 = {}
        while time.time() < deadline:
            req_json("POST", "/workers/heartbeat", {"agent_id": "bw1"})
            _, wl = req_json("GET", "/workers")
            w1 = next(w for w in wl["workers"] if w["agent_id"] == "bw1")
            if w1.get("bridge_ready") is False and w1.get("ready") is False:
                break
            time.sleep(0.5)
        assert w1.get("bridge_ready") is False and w1.get("ready") is False, w1
        checked_before = w1["bridge_checked_at"]
        bridge1.terminate()
        bridge1.wait(timeout=3)
        req_json("POST", "/workers/heartbeat", {"agent_id": "bw1"})
        deadline = time.time() + 12
        w1_after = {}
        while time.time() < deadline:
            _, wl = req_json("GET", "/workers")
            w1_after = next(w for w in wl["workers"] if w["agent_id"] == "bw1")
            if w1_after.get("bridge_checked_at") != checked_before:
                break
            time.sleep(0.4)
        assert w1_after.get("bridge_checked_at") != checked_before, w1_after
        assert w1_after.get("bridge_ready") is False and w1_after.get("ready") is False, w1_after
        print("V061_BRIDGE_PROBE_FAILURE_PRESERVES_READY: YES (paused worker stayed not-ready)")
        unsigned.shutdown()

        # 5.11 v0.7.0：会话驻留 Worker（宿主维持长轮询 + 续租，Agent 只被执行器调用）
        register("man1", ["answer", "review", "objection"])
        register("manm", ["merge"])
        register("res1", ["answer", "review", "objection"])
        _, rrun = req_json("POST", "/runs", {
            "question": "v070 resident worker test",
            "required_agents": ["res1", "man1"], "min_participants": 2,
            "merger_id": "manm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        rrid = rrun["run_id"]
        resident = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "examples" / "resident_worker.py"),
             "--server", BASE, "--agent-id", "res1", "--role", "常驻测试",
             "--capabilities", "answer,review,objection", "--run-id", rrid,
             "--session-dir", str(tmp_root / "res1_session"),
             "--executor-mock", "--executor-sleep", "5", "--renew-sec", "1", "--wait-sec", "5"],
            cwd=str(PROJECT_ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        bridges.append(resident)
        for _ in range(30):
            _, wl = req_json("GET", "/workers")
            if any(w["agent_id"] == "res1" and w["status"] == "online" for w in wl["workers"]):
                break
            time.sleep(0.2)
        answer(rrid, "man1", "man1 的答案：常驻 Worker 测试里的对照答案。")
        st = wait_stage(rrid, "reviewing", timeout=20)
        assert st["stage"] == "reviewing", st
        res1_ans = [t for t in st["tasks"] if t["stage"] == "answering" and t["preferred_agent_id"] == "res1"][0]
        assert res1_ans["status"] == "completed" and res1_ans["attempts"] == 1, res1_ans
        print("V070_RESIDENT_ANSWER_WITH_RENEW: YES (attempts=1, 5s executor > 3s exec timeout)")
        review(rrid, "man1", 8.5)
        st = wait_stage(rrid, "merging", timeout=20)
        assert st["stage"] == "merging", st
        print("V070_RESIDENT_REVIEW: YES")
        merge(rrid, "manm", 0.85, [])
        st = wait_stage(rrid, "objecting", timeout=20)
        assert st["stage"] == "objecting", st
        _, oc = req_json("POST", "/tasks/claim", {"agent_id": "man1", "run_id": rrid})
        if oc.get("has_task"):
            req_json("POST", "/tasks/submit", {
                "agent_id": "man1", "task_id": oc["task_id"], "lease_id": oc["lease_id"],
                "payload": {"agree": True, "objections": [], "suggestions": []},
            })
        st = wait_stage(rrid, "completed", timeout=25)
        assert st["stage"] == "completed", st
        assert st.get("output_path"), st
        assert (tmp_root / "res1_session" / "session.jsonl").exists()
        print("V070_RESIDENT_FULL_RUN: YES ->", str(st["output_path"]).split("\\")[-1])

        # 5.12 v0.8.0：执行适配器状态（process/cdp/page/phase/ready）参与派活门控
        register("adw", ["answer", "review", "objection"])
        _, st0 = req_json("POST", "/workers/adw/state", {
            "state": {"process": True, "cdp": True, "page": True, "phase": "generating", "busy": True, "ready": False},
        })
        assert st0["ok"] and st0["ready"] is False, st0
        _, wl = req_json("GET", "/workers")
        adw = next(x for x in wl["workers"] if x["agent_id"] == "adw")
        assert adw["status"] == "online" and adw["ready"] is False, adw
        _, busy_claim = req_json("POST", "/tasks/claim", {"agent_id": "adw"})
        assert busy_claim.get("has_task") is False and busy_claim.get("reason") == "adapter_not_ready", busy_claim
        assert busy_claim.get("quarantined_until") is None and busy_claim.get("fail_streak") == 0, busy_claim
        print("V080_CLAIM_NOT_READY_REASON: YES (adapter busy != quarantined)")
        register("gate1", ["answer", "review", "objection"])
        register("gatem", ["merge"])
        _, grun2 = req_json("POST", "/runs", {
            "question": "adapter gate test", "required_agents": ["adw", "gate1"],
            "min_participants": 2, "merger_id": "gatem", "quorum_timeout_sec": 1.2, "task_lease_sec": 30,
        })
        time.sleep(1.6)
        _, gst = req_json("GET", f"/runs/{grun2['run_id']}")
        assert gst["stage"] == "failed" and "adw" in gst["absent_agents"], gst
        _, st1 = req_json("POST", "/workers/adw/state", {
            "state": {"process": True, "cdp": True, "page": True, "phase": "idle", "busy": False, "ready": True},
        })
        assert st1["ready"] is True, st1
        print("V080_ADAPTER_STATE_GATE: YES (ready=false 不参与集结，busy 不等于 offline)")

        # 5.13 v0.9.0：运行模式切换 + 两套方案隔离
        _, m0 = req_json("GET", "/mode")
        assert m0["mode"] in ("worker", "cdp"), m0
        req_json("POST", "/mode", {"mode": "worker"})
        register("mode_w", ["answer", "review", "objection"])
        req_json("POST", "/workers/register", {
            "agent_id": "mode_c", "role": "cdp mode", "capabilities": ["answer"],
            "execution_mode": "resident_bridge", "scheme": "cdp",
        })
        mcode, mbody = req_json("POST", "/runs", {
            "question": "mode isolation", "required_agents": ["mode_c", "mode_w"],
            "min_participants": 2, "merger_id": "mode_w", "quorum_timeout_sec": 2,
        })
        assert mcode == 400, (mcode, mbody)
        req_json("POST", "/mode", {"mode": "cdp"})
        _, m1 = req_json("GET", "/mode")
        assert m1["mode"] == "cdp", m1
        req_json("POST", "/mode", {"mode": "worker"})
        _, m2 = req_json("GET", "/mode")
        assert m2["mode"] == "worker", m2
        print("V090_MODE_SWITCH_ISOLATION: YES (跨方案 Agent 直接 400)")

        # 5.9b SSE 推送（run 快照 + 通知流）
        _, srun2 = req_json("POST", "/runs", {
            "question": "v050 sse test",
            "required_agents": ["g1", "g2"], "min_participants": 2,
            "merger_id": "gm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        sid2 = srun2["run_id"]
        got = b""
        with urllib.request.urlopen(urllib.request.Request(f"{BASE}/runs/{sid2}/stream"), timeout=8) as resp:
            assert resp.headers.get("content-type", "").startswith("text/event-stream"), resp.headers
            for _ in range(8):
                got += resp.read(200)
                if b"event: snapshot" in got:
                    break
        assert b"event: snapshot" in got, got[:200]
        print("V050_SSE_SNAPSHOT: YES")
        with urllib.request.urlopen(urllib.request.Request(f"{BASE}/notifications/stream"), timeout=8) as resp:
            assert resp.headers.get("content-type", "").startswith("text/event-stream"), resp.headers
            nchunk = resp.read(200)
        assert b"event: notifications" in nchunk, nchunk
        print("V050_SSE_NOTIFICATIONS: YES")

        # 5.6 v0.4「需人工接管」模式：超时不重试，直接 blocked + needs_human 通知；长轮询
        register("h1", ["answer", "review", "objection"])
        req_json("POST", "/workers/h1/mode", {"execution_mode": "human_in_loop"})
        register("h2", ["answer", "review", "objection"])
        register("hm", ["merge"])
        _, hrun = req_json("POST", "/runs", {
            "question": "human-in-loop takeover test",
            "required_agents": ["h1", "h2"], "min_participants": 2,
            "merger_id": "hm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        hid = hrun["run_id"]
        _, hc = req_json("POST", "/tasks/claim", {"agent_id": "h1", "run_id": hid})
        assert hc["has_task"] and hc["status"] == "awaiting_ack", hc
        time.sleep(2.8)  # ACK 超时（1.5s）→ 不重试，直接 blocked + needs_human
        _, hr = req_json("GET", f"/runs/{hid}")
        hb = [t for t in hr["tasks"] if t["status"] == "blocked" and t["preferred_agent_id"] == "h1"]
        assert hb and hb[0]["blocked_reason"] == "needs_human", hr
        assert hr["stage"] == "paused", hr
        _, hn = req_json("GET", "/notifications?unacked_only=true")
        hn0 = next(n for n in hn["items"] if n["agent_id"] == "h1")
        assert hn0["needs_human"] is True and hn0["action"] == "takeover", hn0
        assert hn0.get("level") == 3, hn0  # 需人工接管 = level 3
        print("V04_HUMAN_TAKEOVER:", hn0["message"])

        # 长轮询：merge 能力探针无任务时应阻塞 ~1.2s 再返回
        register("lp_probe", ["merge"])
        t0 = time.time()
        _, lp = req_json("POST", "/tasks/claim", {"agent_id": "lp_probe", "wait_sec": 1.2})
        waited = time.time() - t0
        assert lp.get("has_task") is False and waited >= 1.0, (waited, lp)
        print("V04_LONG_POLL: YES (waited %.1fs)" % waited)

        # 6. 端到端：mock Worker 仅用于协议联调，控制器本身不产生 mock
        worker_proc = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "agent_worker.py"), "--all", "--mock",
             "--server", BASE, "--interval", "0.3", "--heartbeat", "2.0"],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        online_ids = set()
        for _ in range(25):
            _, wlist = req_json("GET", "/workers")
            online_ids = {w["agent_id"] for w in wlist["workers"] if w["status"] == "online"}
            if {"agent_arch", "agent_perf", "agent_sec", "agent_dba", "merger"}.issubset(online_ids):
                break
            time.sleep(0.3)
        print("WORKERS_ONLINE:", sorted(online_ids))
        _, frun = req_json("POST", "/runs", {
            "question": "如何将这套方案让所有agent知晓以及最终成稿如何保存到obsidian",
            "required_agents": ["agent_arch", "agent_perf", "agent_sec", "agent_dba"],
            "min_participants": 4, "merger_id": "merger",
            "quorum_timeout_sec": 10.0, "task_lease_sec": 30.0,
        })
        frun_id = frun["run_id"]
        fdata = {}
        for _ in range(80):
            _, fdata = req_json("GET", f"/runs/{frun_id}")
            if fdata["stage"] == "completed":
                print("FULL_RUN_COMPLETED:", frun_id, fdata["progress"], "supplement=", fdata["supplement_done"])
                assert fdata["output_path"] and Path(fdata["output_path"]).exists()
                assert str(inbox) in fdata["output_path"], "archive not in test inbox"
                break
            time.sleep(0.4)
        else:
            raise AssertionError(f"Full run did not complete: {fdata}")
        # 7. P0: release 主动回池 + 幂等键 + lease 序列化 + events
        for aid in ("r1", "r2"):
            register(aid, ["answer", "review", "objection"])
        register("rm", ["merge"])
        _, prun = req_json("POST", "/runs", {
            "question": "p0 release/idempotency/events test",
            "required_agents": ["r1", "r2"], "min_participants": 2,
            "merger_id": "rm", "quorum_timeout_sec": 5.0, "task_lease_sec": 30.0,
        })
        pid = prun["run_id"]
        _, stray_claim = req_json("POST", "/tasks/claim", {"agent_id": "r1", "run_id": "no-such-run"})
        assert stray_claim.get("has_task") is False and stray_claim.get("reason") == "run_not_found", stray_claim
        _, still_pending = req_json("GET", f"/runs/{pid}")
        assert all(t["status"] == "pending" for t in still_pending["tasks"] if t["stage"] == "answering"), still_pending["tasks"]
        print("P0_CLAIM_RUN_SCOPE: YES (unknown run_id did not fall back to other runs)")
        _, rc = req_json("POST", "/tasks/claim", {"agent_id": "r1", "run_id": pid})
        assert rc["has_task"]
        bad_code, _ = req_json("POST", "/tasks/release", {"agent_id": "r2", "task_id": rc["task_id"], "lease_id": rc["lease_id"]})
        assert bad_code == 409, bad_code
        _, rel = req_json("POST", "/tasks/release", {"agent_id": "r1", "task_id": rc["task_id"], "lease_id": rc["lease_id"]})
        assert rel["ok"] and rel["status"] == "pending", rel
        _, rc2 = req_json("POST", "/tasks/claim", {"agent_id": "r1", "run_id": pid})
        assert rc2["has_task"] and rc2["task_id"] == rc["task_id"] and rc2["lease_id"] != rc["lease_id"], rc2
        print("P0_RELEASE_AND_RECLAIM: YES")
        key = "idem-" + uuid.uuid4().hex[:8]
        _, s1 = req_json("POST", "/tasks/submit", {"agent_id": "r1", "task_id": rc2["task_id"], "lease_id": rc2["lease_id"], "payload": {"content": "answer from r1"}, "idempotency_key": key})
        assert s1["ok"], s1
        _, s2 = req_json("POST", "/tasks/submit", {"agent_id": "r1", "task_id": rc2["task_id"], "lease_id": rc2["lease_id"], "payload": {"content": "answer from r1"}, "idempotency_key": key})
        assert s2["ok"], s2
        _, pr = req_json("GET", f"/runs/{pid}")
        assert len(pr["answers"]) == 1, pr["answers"]
        print("P0_IDEMPOTENT_SUBMIT: YES (answers=1 after retry)")
        t0 = next(t for t in pr["tasks"] if t["task_id"] == rc2["task_id"])
        assert t0["lease_expires_at"] is not None and t0["attempts"] >= 1, t0
        assert pr["answers"][0]["content_len"] == len("answer from r1"), pr["answers"]
        print("P0_LEASE_SERIALIZED: YES")
        # 幂等键按任务 + Worker 隔离：同 run 的另一份作答复用同 key 不能拿到 r1 的缓存
        _, rc_r2 = req_json("POST", "/tasks/claim", {"agent_id": "r2", "run_id": pid})
        assert rc_r2["has_task"] and rc_r2["task_id"] != rc2["task_id"], rc_r2
        wrong_code, _ = req_json("POST", "/tasks/submit", {
            "agent_id": "r2", "task_id": rc2["task_id"], "lease_id": rc_r2["lease_id"],
            "payload": {"content": "这是 r2 的独立答案，长度足够。"}, "idempotency_key": key,
        })
        assert wrong_code == 409, wrong_code
        r2_submit = {
            "agent_id": "r2", "task_id": rc_r2["task_id"], "lease_id": rc_r2["lease_id"],
            "payload": {"content": "这是 r2 的独立答案，长度足够。"}, "idempotency_key": key,
        }
        mixed_code, mixed_resp = req_json("POST", "/tasks/submit", r2_submit)
        assert mixed_code == 200 and mixed_resp["ok"] and mixed_resp["stage"] == "reviewing", (mixed_code, mixed_resp)
        _, r2_replay = req_json("POST", "/tasks/submit", r2_submit)
        assert r2_replay == mixed_resp, (r2_replay, mixed_resp)
        _, pr_scoped = req_json("GET", f"/runs/{pid}")
        assert len(pr_scoped["answers"]) == 2, pr_scoped["answers"]
        print("P0_IDEMPOTENCY_SCOPED: YES (same key, different worker/task kept separate; replay and wrong worker checked)")
        _, ev = req_json("GET", f"/runs/{pid}/events")
        kinds = {e["kind"] for e in ev["events"]}
        assert {"claimed", "released", "submitted"}.issubset(kinds), kinds
        _, gev = req_json("GET", "/events")
        assert any(e["kind"] == "worker_registered" for e in gev["events"]), gev
        print("P0_EVENTS_APPEND_ONLY: YES (kinds=%s)" % sorted(kinds))

        # 8. P3: 注册表 + 一键拉起 + 体检 + 幂等拉起 + 停止
        _, reg = req_json("GET", "/workers/registry")
        assert any(w["agent_id"] == "reg_mock" for w in reg["workers"]), reg
        _, la = req_json("POST", "/workers/launch", {"agent_id": "reg_mock"})
        assert la["ok"] and la["pid"] > 0, la
        launched_pid = la["pid"]
        reg_mock_online = False
        for _ in range(25):
            _, wl = req_json("GET", "/workers")
            if any(w["agent_id"] == "reg_mock" and w["status"] == "online" for w in wl["workers"]):
                reg_mock_online = True
                break
            time.sleep(0.3)
        assert reg_mock_online, "reg_mock not online after launch"
        _, reg2 = req_json("GET", "/workers/registry")
        entry = next(w for w in reg2["workers"] if w["agent_id"] == "reg_mock")
        assert entry["running"] and entry["pid"] == launched_pid, entry
        _, la2 = req_json("POST", "/workers/launch", {"agent_id": "reg_mock"})
        assert la2["already_running"] and la2["pid"] == launched_pid, la2
        _, st = req_json("POST", "/workers/stop", {"agent_id": "reg_mock"})
        assert st["ok"], st
        print("P3_REGISTRY_LAUNCH_STOP: YES (pid=%d)" % launched_pid)

        print("ALL TESTS PASSED")
    finally:
        for b in bridges:
            try:
                b.terminate()
                b.wait(timeout=3)
            except Exception:
                pass
        if worker_proc:
            worker_proc.terminate()
            worker_proc.wait(timeout=5)
        server.terminate()
        server.wait(timeout=5)
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()

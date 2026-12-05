"""多 Agent 任务队列回归测试（可移植版）。

由 Antigravity scratch/verify_task_queue.py 整理而来，豆包扩展四项新特性：
条件补轮、被动 Worker 孤儿化、租约续期、run 列表接口。

边界约束：所有临时产物（测试 inbox）落在项目内 .test_tmp/，测试结束清理，不出文件夹。
端口走 TEST_BOARD_PORT（默认 8766），绝不占用生产 8765 / 真实 inbox。

运行：python tests/test_multi_agent.py
"""
import json
import os
import shutil
import subprocess
import sys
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


def main() -> None:
    tmp_root = PROJECT_ROOT / ".test_tmp"
    inbox = tmp_root / f"inbox_{uuid.uuid4().hex[:8]}"
    inbox.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HEARTBEAT_TTL_SEC"] = "6.0"
    env["BOARD_PORT"] = str(PORT)
    env["OBSIDIAN_INBOX_DIR"] = str(inbox)
    env["ORPHAN_AFTER_SEC"] = "2.0"  # 加速孤儿化测试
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

    server = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "board_server.py")],
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        env=env,
    )
    worker_proc = None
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
            req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"content": f"ans {aid}"}})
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
        answer(sid, "s1", "ans s1")
        answer(sid, "s2", "ans s2")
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
        answer(oid, "o1", "ans o1")
        answer(oid, "o2", "ans o2")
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
        _, s1 = req_json("POST", "/tasks/submit", {"agent_id": "r1", "task_id": rc2["task_id"], "lease_id": rc2["lease_id"], "payload": {"content": "ans r1"}, "idempotency_key": key})
        assert s1["ok"], s1
        _, s2 = req_json("POST", "/tasks/submit", {"agent_id": "r1", "task_id": rc2["task_id"], "lease_id": rc2["lease_id"], "payload": {"content": "ans r1"}, "idempotency_key": key})
        assert s2["ok"], s2
        _, pr = req_json("GET", f"/runs/{pid}")
        assert len(pr["answers"]) == 1, pr["answers"]
        print("P0_IDEMPOTENT_SUBMIT: YES (answers=1 after retry)")
        t0 = next(t for t in pr["tasks"] if t["task_id"] == rc2["task_id"])
        assert t0["lease_expires_at"] is not None and t0["attempts"] >= 1, t0
        assert pr["answers"][0]["content_len"] == len("ans r1"), pr["answers"]
        print("P0_LEASE_SERIALIZED: YES")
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
        if worker_proc:
            worker_proc.terminate()
            worker_proc.wait(timeout=5)
        server.terminate()
        server.wait(timeout=5)
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
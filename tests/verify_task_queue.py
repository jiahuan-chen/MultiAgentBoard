import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = "http://127.0.0.1:8765"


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


env = dict(os.environ)
env["HEARTBEAT_TTL_SEC"] = "6.0"

server = subprocess.Popen(
    [sys.executable, "board_server.py"],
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

    # 1. Test quorum timeout + absent_agents (NO mock fallback)
    req_json("POST", "/workers/register", {"agent_id": "only_one", "role": "test", "capabilities": ["answer"]})
    _, qrun = req_json(
        "POST",
        "/runs",
        {
            "question": "quorum timeout check",
            "required_agents": ["only_one", "missing_expert"],
            "min_participants": 3,
            "merger_id": "missing_merger",
            "quorum_timeout_sec": 1.2,
        },
    )
    assert qrun["stage"] == "waiting_quorum", qrun
    time.sleep(1.5)
    _, qstatus = req_json("GET", f"/runs/{qrun['run_id']}")
    print("QUORUM_TIMEOUT_TEST:", qstatus["stage"], qstatus["absent_agents"])
    assert qstatus["stage"] == "failed", qstatus
    assert "missing_expert" in qstatus["absent_agents"]
    assert "missing_merger" in qstatus["absent_agents"]

    # 2. Test task lease expiry & worker drop reassignment + blind review isolation
    for aid, caps in [
        ("w1", ["answer", "review", "objection"]),
        ("w2", ["answer", "review", "objection"]),
        ("w3", ["answer", "review", "objection"]),
        ("w_backup", ["answer", "review", "objection"]),
        ("m1", ["merge"]),
    ]:
        req_json("POST", "/workers/register", {"agent_id": aid, "role": aid, "capabilities": caps})

    _, lrun = req_json(
        "POST",
        "/runs",
        {
            "question": "lease reassignment test",
            "required_agents": ["w1", "w2", "w3"],
            "min_participants": 3,
            "merger_id": "m1",
            "quorum_timeout_sec": 5.0,
            "task_lease_sec": 1.5,
        },
    )
    assert lrun["stage"] == "answering", lrun
    lrun_id = lrun["run_id"]

    # w1 claims task, then drops/stalls without submitting
    _, c1 = req_json("POST", "/tasks/claim", {"agent_id": "w1", "run_id": lrun_id})
    assert c1["has_task"] and c1["stage"] == "answering"
    stale_task_id, stale_lease_id = c1["task_id"], c1["lease_id"]

    # Wait for lease to expire (keep w_backup, w2, w3 alive)
    time.sleep(1.8)
    for aid in ("w2", "w3", "w_backup", "m1"):
        req_json("POST", "/workers/heartbeat", {"agent_id": aid})

    # w_backup claims the expired answering task
    _, cb = req_json("POST", "/tasks/claim", {"agent_id": "w_backup", "run_id": lrun_id})
    assert cb["has_task"] and cb["task_id"] == stale_task_id, cb
    assert cb["lease_id"] != stale_lease_id
    print("LEASE_REASSIGNED_TO_BACKUP: YES (task_id =", cb["task_id"], ")")

    # Stale lease from w1 MUST be rejected
    stale_code, _ = req_json(
        "POST",
        "/tasks/submit",
        {
            "agent_id": "w1",
            "task_id": stale_task_id,
            "lease_id": stale_lease_id,
            "payload": {"content": "stale"},
        },
    )
    assert stale_code in (403, 409), f"Expected stale lease reject, got {stale_code}"
    print("STALE_LEASE_REJECTED:", stale_code)

    # Complete answering with w_backup, w2, w3
    req_json("POST", "/tasks/submit", {"agent_id": "w_backup", "task_id": cb["task_id"], "lease_id": cb["lease_id"], "payload": {"content": "ans backup"}})
    for aid in ("w2", "w3"):
        _, c = req_json("POST", "/tasks/claim", {"agent_id": aid, "run_id": lrun_id})
        req_json("POST", "/tasks/submit", {"agent_id": aid, "task_id": c["task_id"], "lease_id": c["lease_id"], "payload": {"content": f"ans {aid}"}})

    # Verify reviewing stage hides agent_id and never gives self-answer
    _, rev_run = req_json("GET", f"/runs/{lrun_id}")
    assert rev_run["stage"] == "reviewing", rev_run
    assert all(a["agent_id"] is None for a in rev_run["answers"]), "Author leaked during review!"
    _, rclaim = req_json("POST", "/tasks/claim", {"agent_id": "w2", "run_id": lrun_id})
    assert "agent_id" not in rclaim["payload"], rclaim
    assert rclaim["payload"]["content"] != "ans w2", "Self-review allowed!"
    print("BLIND_REVIEW_ISOLATION: YES")

    # 3. Full end-to-end test using companion agent_worker.py --all --mock invoked from C:\Users\Windows
    worker_proc = subprocess.Popen(
        [sys.executable, r"D:\Agents\Workspace\Antigravity\agent_worker.py", "--all", "--mock", "--interval", "0.3", "--heartbeat", "2.0"],
        cwd=r"C:\Users\Windows",
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    for _ in range(25):
        _, wlist = req_json("GET", "/workers")
        online_ids = {w["agent_id"] for w in wlist["workers"] if w["status"] == "online"}
        if {"agent_arch", "agent_perf", "agent_sec", "agent_dba", "merger"}.issubset(online_ids):
            break
        time.sleep(0.3)
    print("WORKERS_ONLINE:", sorted(online_ids))

    _, frun = req_json(
        "POST",
        "/runs",
        {
            "question": "如何将这套方案让所有agent知晓以及最终成稿如何保存到obsidian",
            "required_agents": ["agent_arch", "agent_perf", "agent_sec", "agent_dba"],
            "min_participants": 4,
            "merger_id": "merger",
            "quorum_timeout_sec": 10.0,
            "task_lease_sec": 30.0,
        },
    )
    frun_id = frun["run_id"]
    for _ in range(40):
        _, fdata = req_json("GET", f"/runs/{frun_id}")
        if fdata["stage"] == "completed":
            print("FULL_RUN_COMPLETED:", frun_id, fdata["progress"], fdata["output_path"])
            assert fdata["output_path"] and Path(fdata["output_path"]).exists()
            break
        time.sleep(0.4)
    else:
        raise AssertionError(f"Full run did not complete: {fdata}")
finally:
    if worker_proc:
        worker_proc.terminate()
        worker_proc.wait(timeout=5)
    server.terminate()
    server.wait(timeout=5)

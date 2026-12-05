"""CDP 适配器端到端集成测试（需要本机 Chrome + 可启动进程的权限）。

不放进 `test_multi_agent.py`：那个套件要在无浏览器、受限沙箱里也能跑。
本脚本起：测试板（8788）+ 两个 headless Chrome（9401/9402，各自独立 profile/端口）
+ 两个 cdp_worker，创建一个 required=[cdp1,cdp2]、merger=cdp1 的 run，
验证「两个 CDP Agent 全程无人值守」：作答 → 盲评 → 合并（可能补轮）→ 异议 → 归档。

运行：python tests/cdp_e2e.py
可选：--chrome "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKE_PAGE = ROOT / "tests" / "fake_chat.html"
PY = sys.executable
CHROME_DEFAULTS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(base: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with op.open(req, timeout=10) as r:
        return json.loads(r.read().decode())


def get(base: str, path: str) -> dict:
    with op.open(base + path, timeout=10) as r:
        return json.loads(r.read().decode())


def wait_http(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with op.open(url, timeout=1) as r:
                return True
        except Exception:
            time.sleep(0.3)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", default=next((p for p in CHROME_DEFAULTS if Path(p).exists()), ""))
    parser.add_argument("--board-port", type=int, default=8788)
    args = parser.parse_args()
    if not args.chrome:
        print("找不到 Chrome/Edge，跳过 CDP E2E")
        return 2

    tmp = ROOT / ".test_tmp" / f"cdp_e2e_{int(time.time())}"
    tmp.mkdir(parents=True, exist_ok=True)
    inbox = tmp / "inbox"
    base = f"http://127.0.0.1:{args.board_port}"
    procs: list[subprocess.Popen] = []
    try:
        env = dict(os.environ)
        env.update({
            "BOARD_PORT": str(args.board_port),
            "OBSIDIAN_INBOX_DIR": str(inbox),
            "DESKTOP_NOTIFY": "0",
            "HEARTBEAT_TTL_SEC": "30",
        })
        procs.append(subprocess.Popen([PY, str(ROOT / "board_server.py")], cwd=str(ROOT),
                                      env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        assert wait_http(base + "/health", 20), "board 没起来"

        page = FAKE_PAGE.as_uri()
        workers = []
        for i, (port, aid, role, caps) in enumerate([
            (9401, "cdp1", "CDP 架构", "answer,review,objection,merge"),
            (9402, "cdp2", "CDP 性能", "answer,review,objection"),
        ], start=1):
            profile = tmp / f"prof{i}"
            procs.append(subprocess.Popen([
                args.chrome, "--headless=new", "--disable-gpu", "--disable-breakpad",
                "--no-first-run", "--no-default-browser-check",
                "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={port}",
                f"--user-data-dir={profile}", page,
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            assert wait_http(f"http://127.0.0.1:{port}/json/list", 25), f"CDP {port} 没起来"
            workers.append(subprocess.Popen([
                PY, str(ROOT / "examples" / "cdp_worker.py"),
                "--board", base, "--agent-id", aid, "--cdp-port", str(port),
                "--role", role, "--capabilities", caps,
                "--wait-sec", "10", "--poll-sec", "0.5", "--settle-sec", "1.2",
            ], cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        procs.extend(workers)

        for _ in range(40):
            w = get(base, "/workers")
            ids = {x["agent_id"] for x in w["workers"] if x["status"] == "online"}
            if {"cdp1", "cdp2"} <= ids:
                break
            time.sleep(0.5)
        print("online:", sorted(ids))

        run = post(base, "/runs", {
            "question": "CDP E2E：两个 CDP Agent 全程无人值守走完四阶段",
            "required_agents": ["cdp1", "cdp2"], "min_participants": 2,
            "merger_id": "cdp1", "quorum_timeout_sec": 15, "task_lease_sec": 120,
            "max_wall_sec": 600,
        })
        rid = run["run_id"]
        print("run:", rid, run["stage"], run["participants"])

        deadline = time.time() + 180
        last = None
        while time.time() < deadline:
            r = get(base, f"/runs/{rid}")
            snap = (r["stage"], r["progress"]["answers"], r["progress"]["reviews"],
                    r["progress"]["merged"], r["progress"]["objections"])
            if snap != last:
                print(time.strftime("%H:%M:%S"), r["stage"], r["progress"], "|", r["current_turn"]["label"])
                last = snap
            if r["stage"] in ("completed", "failed"):
                break
            time.sleep(1)
        else:
            print("TIMEOUT")
            return 1

        assert r["stage"] == "completed", r.get("error") or r["stage"]
        assert r.get("output_path") and Path(r["output_path"]).exists(), r.get("output_path")
        assert len(r["answers"]) >= 2 and len(r["objections"]) == 2, r["progress"]
        print("E2E PASSED:", r["output_path"])
        print("scores:", r["score_board"], "| supplement:", r.get("supplement_done"))
        return 0
    finally:
        for p in reversed(procs):
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

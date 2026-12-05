import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
server = subprocess.Popen([sys.executable, "board_server.py"], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
worker = subprocess.Popen([sys.executable, "agent_worker.py", "--all", "--mock"], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

try:
    for _ in range(20):
        try:
            with opener.open("http://127.0.0.1:8765/health", timeout=2) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.3)

    req = urllib.request.Request(
        "http://127.0.0.1:8765/runs",
        data=json.dumps({"question": "external worker test", "mode": "external"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=5) as r:
        run_id = json.loads(r.read().decode("utf-8"))["run_id"]

    for _ in range(30):
        with opener.open(f"http://127.0.0.1:8765/runs/{run_id}", timeout=5) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d["stage"] == "completed":
            print("EXTERNAL_VERIFIED:", d["run_id"], d["progress"], d["output_path"])
            assert Path(d["output_path"]).exists()
            break
        time.sleep(0.4)
    else:
        raise AssertionError("External worker run timed out")
finally:
    worker.terminate()
    server.terminate()
    worker.wait(timeout=5)
    server.wait(timeout=5)

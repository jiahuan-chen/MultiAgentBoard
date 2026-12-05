import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

proc = subprocess.Popen(
    [sys.executable, "board_server.py"],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
)
try:
    for _ in range(20):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8765/health", timeout=1) as resp:
                print("HEALTH:", resp.read().decode("utf-8"))
                break
        except Exception:
            if proc.poll() is not None:
                print("SERVER EXITED EARLY:")
                print(proc.stdout.read() if proc.stdout else "")
                sys.exit(1)
            time.sleep(0.3)
    else:
        print("HEALTH TIMEOUT")
        if proc.stdout:
            proc.terminate()
            print(proc.stdout.read())
        sys.exit(1)

    # Check HTML submit page loads
    with urllib.request.urlopen("http://127.0.0.1:8765/", timeout=2) as resp:
        html = resp.read().decode("utf-8")
        assert "提交任务并开始" in html, "Submit page missing button"
    print("WEB_SUBMIT_PAGE: OK")

    # Submit mock run
    req = urllib.request.Request(
        "http://127.0.0.1:8765/runs",
        data=json.dumps(
            {
                "question": "如何将这套方案让所有agent知晓以及最终成稿如何保存到obsidian",
                "mode": "mock",
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        created = json.loads(resp.read().decode("utf-8"))
    print("CREATED:", created)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    run_id = created["run_id"]
    final_data = None
    for idx in range(40):
        with opener.open(f"http://127.0.0.1:8765/runs/{run_id}", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        print(f"POLL {idx}: stage={data['stage']} progress={data['progress']}")
        if data["stage"] == "completed":
            final_data = data
            break
        time.sleep(0.3)

    assert final_data is not None, f"Did not complete in time: {data}"
    print("FINAL_STAGE:", final_data["stage"])
    print("PROGRESS:", final_data["progress"])
    print("SCORE_BOARD:", final_data["score_board"])
    print("TOP2:", final_data["top2_answer_ids"])
    print("OUTPUT_PATH:", final_data["output_path"])
    assert final_data["output_path"] and Path(final_data["output_path"]).exists(), "Archive file missing!"
    print("ARCHIVE_VERIFIED: YES")
finally:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=5)
        print("SERVER_LOG:\n", out)
    except Exception:
        proc.kill()

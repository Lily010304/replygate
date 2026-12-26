"""End to end with a real n8n: webhook -> API -> human approval -> n8n sends -> report.

Needs Node.js and n8n. Usage: python scripts/e2e.py path/to/node_modules/n8n/bin/n8n
Uses ports 8000, 8025 and 5678 on 127.0.0.1, and a throwaway n8n folder.
"""
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
n8n_bin = sys.argv[1]
work = Path(tempfile.mkdtemp(prefix="replygate-e2e-"))
auto, human = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
env = {**os.environ, "REPLYGATE_AUTOMATION_KEY": auto, "REPLYGATE_REVIEWER_KEY": human,
       "REPLYGATE_DB": str(work / "replygate.db"), "N8N_USER_FOLDER": str(work),
       "N8N_LISTEN_ADDRESS": "127.0.0.1", "N8N_PORT": "5678", "N8N_DIAGNOSTICS_ENABLED": "false",
       "N8N_VERSION_NOTIFICATIONS_ENABLED": "false", "N8N_TEMPLATES_ENABLED": "false"}
env.pop("LLM_BASE_URL", None)
running = []


def start(name, *command):
    log = open(work / f"{name}.log", "w", encoding="utf-8")
    process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    running.append(process)


def wait(what, check, seconds=90):
    end = time.time() + seconds
    while time.time() < end:
        try:
            value = check()
            if value:
                return value
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(1)
    raise SystemExit(f"FAIL: timed out waiting for {what}; logs in {work}")


def n8n(*args):
    done = subprocess.run(["node", n8n_bin, *args], env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300)
    if done.returncode:
        raise SystemExit(f"n8n {args[0]} failed:\n{done.stdout}{done.stderr}")


# n8n 1.x activates with update:workflow, 2.x with publish:workflow
major = int(json.loads((Path(n8n_bin).parent.parent / "package.json").read_text("utf-8"))["version"].split(".")[0])

try:
    credential = work / "credential.json"
    credential.write_text(json.dumps([{"id": "replygateAuto1", "name": "replygate automation key",
                                       "type": "httpHeaderAuth",
                                       "data": {"name": "X-API-Key", "value": auto}}]))
    n8n("import:credentials", f"--input={credential}")
    credential.unlink()
    for file, workflow_id in (("intake", "replygateIntake1"), ("sender", "replygateSender1")):
        n8n("import:workflow", f"--input={ROOT / 'n8n' / (file + '.json')}")
        if major >= 2:
            n8n("publish:workflow", f"--id={workflow_id}")
        else:
            n8n("update:workflow", f"--id={workflow_id}", "--active=true")

    start("api", sys.executable, "-m", "uvicorn", "--factory", "replygate.app:from_env", "--port", "8000")
    start("mailbox", sys.executable, "examples/mailbox.py")
    start("n8n", "node", n8n_bin, "start")
    api = httpx.Client(base_url="http://127.0.0.1:8000", headers={"X-API-Key": human})
    wait("API", lambda: api.get("/health").is_success)
    hook = "http://127.0.0.1:5678/webhook/support-message"
    message = {"source": "demo", "external_id": "evt-1", "sender": "customer@example.com",
               "subject": "Charged twice", "body": "Please refund the second payment."}

    first = wait("n8n webhook", lambda: (r := httpx.post(hook, json=message, timeout=30)).is_success and r.json(), 180)
    again = httpx.post(hook, json=message, timeout=30).json()
    assert first["created"] and not again["created"] and first["id"] == again["id"], (first, again)
    print("PASS webhook intake, redelivery stored once")

    bad = {**message, "external_id": "evt-2", "sender": "nobody@example.invalid"}
    bad_id = httpx.post(hook, json=bad, timeout=30).json()["id"]
    time.sleep(13)
    assert httpx.get("http://127.0.0.1:8025").json() == []
    print("PASS nothing sent before approval")

    for message_id in (first["id"], bad_id):
        api.post(f"/messages/{message_id}/approve", json={"version": 1, "reviewer": "demo"}).raise_for_status()
    delivery = lambda i: api.get(f"/messages/{i}").json()["delivery"]
    wait("delivery", lambda: delivery(first["id"])["state"] == "sent")
    wait("refusals", lambda: delivery(bad_id)["state"] == "dead")
    time.sleep(13)
    sent = httpx.get("http://127.0.0.1:8025").json()
    assert len(sent) == 1 and sent[0]["key"] == f"replygate-{first['id']}", sent
    print("PASS approved reply sent exactly once and reported")
    assert delivery(bad_id)["attempts"] == 3
    print("PASS refused address retried 3 times, then parked for a person")
finally:
    for process in running:
        process.terminate()

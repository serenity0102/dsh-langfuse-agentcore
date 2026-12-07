"""List the Langfuse traces of one session and check the expected count.

Usage: check-session.py <session_id> <expected_trace_count> <out.json>
Reads LF_HOST/LF_PK/LF_SK from env (injected by asm-exec); never prints them.
"""
import base64, json, os, sys, time, urllib.request

sid, expected, out_path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
host = os.environ["LF_HOST"].rstrip("/")
auth = base64.b64encode(f'{os.environ["LF_PK"]}:{os.environ["LF_SK"]}'.encode()).decode()


def get(path):
    req = urllib.request.Request(host + path, headers={"Authorization": "Basic " + auth})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


traces = []
for _ in range(36):  # ingestion is asynchronous: wait for all turns to land
    traces = get(f"/api/public/traces?sessionId={sid}&limit=50").get("data", [])
    if len(traces) >= expected:
        break
    time.sleep(5)

traces.sort(key=lambda t: t["timestamp"])
json.dump(traces, open(out_path, "w"), ensure_ascii=False, indent=2)
project = get("/api/public/projects")["data"][0]["id"]
for n, t in enumerate(traces, 1):
    user_input = json.dumps(t.get("input"), ensure_ascii=False)
    print(f"   trace {n}: {t.get('name') or '(unnamed: Python POST /invocations)'} id={t['id']} {t['timestamp']} "
          f"latency={t.get('latency')}s "
          f"observations={len(t.get('observations') or [])} input={user_input[:80]}")
print(f"   session UI={host}/project/{project}/sessions/{sid}")
if len(traces) != expected:
    sys.exit(f"FAIL: expected {expected} traces in session {sid}, found {len(traces)}")

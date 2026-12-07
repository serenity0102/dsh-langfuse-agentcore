"""Find a Langfuse trace for an AgentCore invocation and summarise it.

Usage: check-trace.py (--trace <trace_id> | --session <session_id>) <out.json>
  --trace    adapter mode (TRACING_MODE=adapter returns the trace id)
  --session  plugin mode (@loongsuite/dsh-plugin; trace found via langfuse.session.id)
Reads LF_HOST/LF_PK/LF_SK from env (injected by asm-exec); never prints them.
"""
import base64, collections, json, os, sys, time, urllib.error, urllib.request

mode, key, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
host = os.environ["LF_HOST"].rstrip("/")
auth = base64.b64encode(f'{os.environ["LF_PK"]}:{os.environ["LF_SK"]}'.encode()).decode()


def get(path):
    req = urllib.request.Request(host + path, headers={"Authorization": "Basic " + auth})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def find_trace_id():
    if mode == "--trace":
        return key
    for attempt in range(36):  # ingestion is asynchronous
        page = get(f"/api/public/traces?sessionId={key}&limit=10") or {}
        # CW_OBSERVABILITY=on also puts the Python (ADOT) invocation trace in the session: prefer the DSH plugin trace.
        plugin = [t for t in page.get("data", []) if t.get("name") == "enter_ai_application_system"]
        if plugin or (page.get("data") and len(page["data"]) == 1 and attempt > 6):
            return (plugin or page["data"])[0]["id"]
        time.sleep(5)
    sys.exit(f"FAIL: no trace for session {key}")


trace_id, trace, last = find_trace_id(), None, -1
for _ in range(36):  # wait until the observation count stops growing
    trace = get(f"/api/public/traces/{trace_id}")
    n = len((trace or {}).get("observations", []))
    if n and n == last:
        break
    last = n
    time.sleep(5)
if not trace or not trace.get("observations"):
    sys.exit("FAIL: trace not found in Langfuse")

json.dump(trace, open(out_path, "w"), ensure_ascii=False, indent=2)
project = get("/api/public/projects")["data"][0]["id"]
obs = trace["observations"]
gens = [o for o in obs if o["type"] == "GENERATION"]


def usage(*names):  # adapter and plugin use different cache key names
    return sum((o.get("usageDetails") or {}).get(n, 0) for o in gens for n in names)


print(f"   trace={trace_id} name={trace['name']} sessionId={trace.get('sessionId')} tags={trace.get('tags')}")
print(f"   observations={dict(collections.Counter(o['type'] for o in obs))}")
print(f"   models={sorted({o.get('model') for o in gens})} tokens input={usage('input')} output={usage('output')} "
      f"cache_read={usage('cache_read_input_tokens', 'input_cached_tokens')} "
      f"cache_write={usage('cache_creation_input_tokens', 'input_cache_creation')}")
print(f"   tools={[o['name'].removeprefix('tool:') for o in sorted(obs, key=lambda o: o['startTime']) if o['type'] == 'TOOL']}")
print(f"   latency={trace.get('latency')}s  UI={host}/project/{project}/traces/{trace_id}")
if trace.get("sessionId"):
    print(f"   session UI={host}/project/{project}/sessions/{trace['sessionId']}")

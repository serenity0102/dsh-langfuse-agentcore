"""Parity check for one AgentCore session: Langfuse vs AgentCore Observability (CloudWatch Transaction Search).

Usage: check-observability.py <session_id> <span_log_group> <out_dir>
  span_log_group: where X-Ray delivers the spans (AgentCore unified destination: the runtime log group, stream
  `spans`; otherwise `aws/spans`). Langfuse creds: LF_HOST/LF_PK/LF_SK env (asm-exec), never printed.
  AWS: default credential chain, region us-east-1 (read-only: Logs Insights StartQuery/GetQueryResults).

Compares by span id (both backends receive the SAME spans): every container-originated span (resource
telemetry.sdk.language python|nodejs) must exist in both. Platform-only spans (emitted by the AgentCore service,
no SDK language) are allowed in CloudWatch only. Exit 1 on any missing span or when a side has no spans.
Writes langfuse.json, cloudwatch.json, parity.txt into out_dir.
"""
import base64, collections, json, os, sys, time, urllib.parse, urllib.request

import boto3

sid, log_group, out_dir = sys.argv[1], sys.argv[2], sys.argv[3]
REGION = "us-east-1"
os.makedirs(out_dir, exist_ok=True)
host = os.environ["LF_HOST"].rstrip("/")
auth = base64.b64encode(f'{os.environ["LF_PK"]}:{os.environ["LF_SK"]}'.encode()).decode()
logs = boto3.client("logs", region_name=REGION)
CONTENT_KEYS = ("gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.tool.call.arguments",
                "gen_ai.tool.call.result", "gen_ai.system_instructions")


def lf(path):
    req = urllib.request.Request(host + path, headers={"Authorization": "Basic " + auth})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def langfuse_spans():
    """{span_id: record} for every observation of every trace in the session (waits until stable)."""
    last, spans, traces = -1, {}, []
    for _ in range(60):
        traces = lf(f"/api/public/traces?sessionId={urllib.parse.quote(sid)}&limit=50").get("data", [])
        spans = {}
        for t in traces:
            for o in (lf(f"/api/public/traces/{t['id']}") or {}).get("observations", []):
                attrs = (o.get("metadata") or {}).get("attributes") or {}
                spans[o["id"]] = {"trace": o["traceId"], "name": o["name"], "type": o["type"],
                                  "usage": o.get("usageDetails") or {},
                                  # Langfuse moves gen_ai.* content attributes into the observation's input/output
                                  "content": any(k in attrs for k in CONTENT_KEYS) or bool(o.get("input") or o.get("output")),
                                  "session": attrs.get("session.id"), "lf_session": t.get("sessionId"),
                                  "in": attrs.get("gen_ai.usage.input_tokens"), "out": attrs.get("gen_ai.usage.output_tokens"),
                                  "llm": attrs.get("gen_ai.operation.name") == "chat"}
        if spans and len(spans) == last:
            return traces, spans
        last = len(spans)
        time.sleep(10)
    return traces, spans


def insights(query, minutes=240):
    now = int(time.time())
    qid = logs.start_query(logGroupNames=[log_group], startTime=now - minutes * 60, endTime=now + 300,
                           queryString=query, limit=10000)["queryId"]
    while True:
        r = logs.get_query_results(queryId=qid)
        if r["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            return [{f["field"]: f["value"] for f in row} for row in r["results"]]
        time.sleep(1)


def hex_id(value):
    return value.replace("1-", "", 1).replace("-", "") if value.startswith("1-") else value


def cloudwatch_spans(trace_ids):
    """{span_id: record} for every span of the session's traces in the span log group."""
    ids = ", ".join(f'"{t}"' for t in sorted(trace_ids))
    session_filter = f'attributes.session.id = "{sid}"' + (f" or traceId in [{ids}]" if ids else "")
    stream = "" if log_group == "aws/spans" else '@logStream = "spans" and '  # unified destination: agent log group
    spans = {}
    for row in insights(f"fields @message | filter {stream}({session_filter}) | limit 10000"):
        d = json.loads(row["@message"])
        if "spanId" not in d:
            continue
        res = (d.get("resource") or {}).get("attributes") or {}
        attrs = d.get("attributes") or {}
        spans[d["spanId"]] = {"trace": hex_id(d["traceId"]), "name": d.get("name"), "kind": d.get("kind"),
                              "scope": (d.get("scope") or {}).get("name"), "lang": res.get("telemetry.sdk.language"),
                              "service": res.get("service.name"), "session": attrs.get("session.id"),
                              "content": any(k in attrs for k in CONTENT_KEYS), "events": len(d.get("events") or []),
                              "in": attrs.get("gen_ai.usage.input_tokens"), "out": attrs.get("gen_ai.usage.output_tokens"),
                              # for check-metrics.py (cross-check of the metrics against these spans)
                              "cache_read": attrs.get("gen_ai.usage.cache_read.input_tokens"),
                              "cache_write": attrs.get("gen_ai.usage.cache_creation.input_tokens"),
                              "tool": attrs.get("gen_ai.tool.name"), "start": d.get("startTimeUnixNano"),
                              "llm": attrs.get("gen_ai.operation.name") == "chat"}
    return spans


lf_traces, lf_spans = langfuse_spans()
json.dump({"traces": lf_traces, "spans": lf_spans}, open(f"{out_dir}/langfuse.json", "w"), ensure_ascii=False, indent=1)
trace_ids = {s["trace"] for s in lf_spans.values()}
cw_spans, last = {}, -1
for attempt in range(40):  # Transaction Search indexing takes a few minutes
    cw_spans = cloudwatch_spans(trace_ids | {s["trace"] for s in cw_spans.values()})
    container = {k for k, v in cw_spans.items() if v["lang"]}
    if container >= set(lf_spans) and len(cw_spans) == last:
        break
    last = len(cw_spans)
    print(f"   waiting for CloudWatch indexing: {len(container)}/{len(lf_spans)} container spans", flush=True)
    time.sleep(20)
json.dump(cw_spans, open(f"{out_dir}/cloudwatch.json", "w"), ensure_ascii=False, indent=1)

container_cw = {k: v for k, v in cw_spans.items() if v["lang"]}
platform_cw = {k: v for k, v in cw_spans.items() if not v["lang"]}
missing_cw = sorted(set(lf_spans) - set(cw_spans))
missing_lf = sorted(set(container_cw) - set(lf_spans))

lines = []
p = lines.append
p(f"session {sid}")
p(f"{'span name (CloudWatch)':<46} {'source':<7} {'Langfuse':>8} {'CloudWatch':>10}")
by_name = collections.defaultdict(lambda: [0, 0])
for k, v in container_cw.items():
    by_name[(v["lang"], v["name"] or "")][1] += 1
    by_name[(v["lang"], v["name"] or "")][0] += k in lf_spans
for (lang, name), (a, b) in sorted(by_name.items()):
    p(f"{name[:46]:<46} {lang:<7} {a:>8} {b:>10}")
for (name, kind), n in sorted(collections.Counter((v["name"], v["kind"]) for v in platform_cw.values()).items()):
    p(f"{(name or '')[:46]:<46} {'platfm':<7} {'-':>8} {n:>10}   (AgentCore service span, CloudWatch only)")
p("")


def tokens(spans, key):  # raw GenAI attribute on the LLM (chat) spans, identical source on both sides
    return sum(int(float(v[key] or 0)) for v in spans.values() if v["llm"])


p(f"{'metric':<46} {'':<7} {'Langfuse':>8} {'CloudWatch':>10}")
for label, a, b in [
    ("traces (Python invocation + DSH agent)", len({v['trace'] for v in lf_spans.values()}), len({v['trace'] for v in container_cw.values()})),
    ("container spans", len(lf_spans), len(container_cw)),
    ("spans with session.id = this session", sum(v["session"] == sid for v in lf_spans.values()), sum(v["session"] == sid for v in container_cw.values())),
    ("spans with GenAI content (prompts/tool I/O)", sum(v["content"] for v in lf_spans.values()), sum(v["content"] for v in container_cw.values())),
    ("LLM spans (gen_ai.operation.name=chat)", sum(v["llm"] for v in lf_spans.values()), sum(v["llm"] for v in container_cw.values())),
    ("tokens input (gen_ai.usage.input_tokens)", tokens(lf_spans, "in"), tokens(container_cw, "in")),
    ("tokens output (gen_ai.usage.output_tokens)", tokens(lf_spans, "out"), tokens(container_cw, "out")),
    ("span events (CloudWatch span JSON)", "-", sum(v["events"] for v in container_cw.values())),
]:
    p(f"{label:<46} {'':<7} {a:>8} {b:>10}")
p(f"Langfuse sessions view: {len({t['id'] for t in lf_traces})} traces under sessionId={sid}; "
  f"Langfuse-derived usage (GENERATION usageDetails): " +
  str({k: sum(v["usage"].get(k, 0) for v in lf_spans.values()) for k in ("input", "output", "input_cached_tokens", "input_cache_creation")}))
p(f"Langfuse types: {dict(collections.Counter(v['type'] for v in lf_spans.values()))}")
p(f"CloudWatch kinds: {dict(collections.Counter(v['kind'] for v in container_cw.values()))}; "
  f"scopes: {dict(collections.Counter(v['scope'] for v in container_cw.values()))}")
p(f"missing in CloudWatch: {len(missing_cw)} {[lf_spans[k]['name'] for k in missing_cw][:10]}")
p(f"missing in Langfuse:   {len(missing_lf)} {[container_cw[k]['name'] for k in missing_lf][:10]}")
project = lf("/api/public/projects")["data"][0]["id"]
p(f"Langfuse session UI: {host}/project/{project}/sessions/{urllib.parse.quote(sid)}")
p(f"CloudWatch GenAI Observability: https://{REGION}.console.aws.amazon.com/cloudwatch/home?region={REGION}#gen-ai-observability/agent-core")
for t in sorted({v["trace"] for v in container_cw.values()}):
    p(f"CloudWatch trace: https://{REGION}.console.aws.amazon.com/cloudwatch/home?region={REGION}#xray:traces/1-{t[:8]}-{t[8:]}")
if log_group != "aws/spans":  # ADOT logs of the Python process (CloudWatch only: Langfuse has no logs ingest)
    likes = " or ".join(f'@message like "{t}"' for t in sorted({v["trace"] for v in container_cw.values()}))
    rows = insights(f'filter @logStream = "otel-rt-logs" and ({likes}) | stats count(*) as n') if likes else []
    p(f"ADOT log records (otel-rt-logs) correlated to these traces: {rows[0]['n'] if rows else 0} (CloudWatch only)")
report = "\n".join(lines)
print("\n".join("   " + line for line in lines))
open(f"{out_dir}/parity.txt", "w").write(report + "\n")
if not lf_spans or not container_cw or missing_cw or missing_lf:
    sys.exit("FAIL: Langfuse and CloudWatch do not hold the same container spans for this session")
print("   PARITY OK")

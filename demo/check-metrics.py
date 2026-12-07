"""AgentCore Observability METRICS check for one run: CloudWatch OTLP metrics (PromQL) vs the run's spans.

Usage: check-metrics.py <runtime_id> <start_epoch> <out_dir> [turns]
  runtime_id   e.g. <runtime-id> (series filter: @resource.cloud.resource_id)
  start_epoch  run start (unix seconds); the window is [start_epoch, now]  (PromQL range selector max 1 d)
  out_dir      holds cloudwatch.json written by check-observability.py (the session's spans = ground truth)
  turns        number of invocations in the run (default: count of POST /invocations spans)

Why PromQL: metrics sent to https://monitoring.<region>.amazonaws.com/v1/metrics are stored in CloudWatch's
OpenTelemetry metrics store and are queryable with PromQL only (Query Studio, or the Prometheus-compatible API
POST /api/v1/query signed with SigV4 service `monitoring`); classic ListMetrics / namespaces do not show them.
All series are DELTA (cw_metrics.py; plugin via OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta), so a run's
total is `sum_over_time(<metric>[window])` (histograms: histogram_count / histogram_sum of it).
Read-only; needs cloudwatch:GetMetricData + cloudwatch:ListMetrics. Writes metrics.json + metrics.txt to out_dir.
Exit 1 when an expected metric is missing or a cross-check differs (tolerance 0: same events, counted twice).
Assumes no other session ran on this runtime inside the window (series carry no session label by design).
"""
import collections, json, sys, time, urllib.error, urllib.parse, urllib.request

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

REGION = "us-east-1"
runtime_id, start, out_dir = sys.argv[1], int(sys.argv[2]), sys.argv[3]
creds = boto3.Session(region_name=REGION).get_credentials()
SEL = f'"@resource.cloud.resource_id"=~".*:runtime/{runtime_id}/.*"'


def promql(query, at):
    """Instant query via the Prometheus-compatible API (form POST: no query-string signing pitfalls)."""
    url = f"https://monitoring.{REGION}.amazonaws.com/api/v1/query"
    body = urllib.parse.urlencode({"query": query, "time": at}, quote_via=urllib.parse.quote)
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    req = AWSRequest(method="POST", url=url, data=body, headers=headers)
    SigV4Auth(creds.get_frozen_credentials(), "monitoring", REGION).add_auth(req)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body.encode(), method="POST",
                                                           headers=dict(req.headers)), timeout=30) as r:
            return json.load(r)["data"]["result"]
    except urllib.error.HTTPError as err:
        sys.exit(f"FAIL: PromQL {err.code}: {err.read()[:300]!r} for {query}")


# (metric, kind, group-by labels). kind: counter -> sum; hist -> count + sum.
CATALOG = [
    ("dsh.agent.invocations", "counter", ["finish_reason", "tracing.mode", "error.type"]),
    ("dsh.agent.invocation.duration", "hist", ["finish_reason"]),
    ("dsh.agent.turn.steps", "hist", ["finish_reason"]),
    ("dsh.agent.tool.calls", "counter", ["gen_ai.tool.name", "error"]),
    ("dsh.agent.tool.duration", "hist", ["gen_ai.tool.name"]),
    ("dsh.agent.llm.attempt_failures", "counter", ["gen_ai.request.model", "error.type"]),
    ("dsh.agent.llm.cache.tokens", "counter", ["gen_ai.token.type"]),
    ("dsh.agent.job.duration", "hist", ["job.kind", "job.status"]),
    ("dsh.observability.export.errors", "counter", ["signal"]),
    ("gen_ai.client.token.usage", "hist", ["gen_ai.token.type", "gen_ai.request.model"]),
    ("gen_ai.client.operation.duration", "hist", ["gen_ai.operation.name"]),
]
OPTIONAL = {"dsh.agent.llm.attempt_failures", "dsh.observability.export.errors"}  # absent = 0 (nothing failed)


def collect(at):
    window = f"{max(60, at - start + 60)}s"
    rows = []
    for name, kind, labels in CATALOG:
        by = ", ".join(f'"{label}"' for label in labels)
        sel = f'{{"{name}", {SEL}}}'
        exprs = ([("sum", f"sum by ({by}) (sum_over_time({sel}[{window}]))")] if kind == "counter" else
                 [("count", f"sum by ({by}) (histogram_count(sum_over_time({sel}[{window}])))"),
                  ("sum", f"sum by ({by}) (histogram_sum(sum_over_time({sel}[{window}])))")])
        for stat, expr in exprs:
            for r in promql(expr, at):
                rows.append({"metric": name, "stat": stat, "labels": {k: v for k, v in r["metric"].items()},
                             "value": float(r["value"][1])})
    return window, rows


def total(rows, metric, stat="sum", **match):
    return sum(r["value"] for r in rows if r["metric"] == metric and r["stat"] == stat
               and all(r["labels"].get(k) == v for k, v in match.items()))


spans = json.load(open(f"{out_dir}/cloudwatch.json"))
container = [s for s in spans.values() if s.get("lang")]
llm = [s for s in container if s["llm"]]
turns = int(sys.argv[4]) if len(sys.argv) > 4 else sum(s["name"] == "POST /invocations" for s in container)
tools = collections.Counter((s.get("tool") or (s["name"] or "").split(" ", 1)[-1])
                            for s in container if (s["name"] or "").startswith("execute_tool "))
expected = {  # check label -> (value from spans, value-from-metrics function)
    "invocations == turns": (turns, lambda r: total(r, "dsh.agent.invocations")),
    "invocations completed == turns": (turns, lambda r: total(r, "dsh.agent.invocations", finish_reason="completed")),
    "invocation.duration count == turns": (turns, lambda r: total(r, "dsh.agent.invocation.duration", "count")),
    "turn.steps count == turns": (turns, lambda r: total(r, "dsh.agent.turn.steps", "count")),
    "turn.steps sum == 'react step' spans": (sum(s["name"] == "react step" for s in container),
                                             lambda r: total(r, "dsh.agent.turn.steps")),
    "LLM calls (operation.duration count) == chat spans": (
        len(llm), lambda r: total(r, "gen_ai.client.operation.duration", "count", **{"gen_ai.operation.name": "chat"})),
    "token.usage input sum == span input_tokens": (
        sum(int(float(s["in"] or 0)) for s in llm),
        lambda r: total(r, "gen_ai.client.token.usage", **{"gen_ai.token.type": "input"})),
    "token.usage output sum == span output_tokens": (
        sum(int(float(s["out"] or 0)) for s in llm),
        lambda r: total(r, "gen_ai.client.token.usage", **{"gen_ai.token.type": "output"})),
    "token.usage input count == chat spans": (
        len(llm), lambda r: total(r, "gen_ai.client.token.usage", "count", **{"gen_ai.token.type": "input"})),
    "cache.tokens cache_read == span cache_read": (
        sum(int(float(s.get("cache_read") or 0)) for s in llm),
        lambda r: total(r, "dsh.agent.llm.cache.tokens", **{"gen_ai.token.type": "cache_read"})),
    "cache.tokens cache_creation == span cache_creation": (
        sum(int(float(s.get("cache_write") or 0)) for s in llm),
        lambda r: total(r, "dsh.agent.llm.cache.tokens", **{"gen_ai.token.type": "cache_creation"})),
    "tool.calls == execute_tool spans": (sum(tools.values()), lambda r: total(r, "dsh.agent.tool.calls")),
    "tool.duration count == execute_tool spans": (sum(tools.values()),
                                                  lambda r: total(r, "dsh.agent.tool.duration", "count")),
    "job.duration count == 'dsh.event job/settled' spans": (
        sum(s["name"] == "dsh.event job/settled" for s in container),
        lambda r: total(r, "dsh.agent.job.duration", "count")),
    "llm.attempt_failures == 'dsh.event assistant/attempt' spans": (
        sum(s["name"] == "dsh.event assistant/attempt" for s in container),
        lambda r: total(r, "dsh.agent.llm.attempt_failures")),
    "observability.export.errors == 0": (0, lambda r: total(r, "dsh.observability.export.errors")),
}
for name, n in tools.items():
    expected[f"tool.calls{{gen_ai.tool.name={name}}} == execute_tool {name} spans"] = (
        n, lambda r, name=name: total(r, "dsh.agent.tool.calls", **{"gen_ai.tool.name": name}))


def evaluate(rows):
    present = {r["metric"] for r in rows}
    missing = [n for n, _k, _l in CATALOG if n not in present and n not in OPTIONAL]
    results = [(label, want, got(rows)) for label, (want, got) in expected.items()]
    return missing, results


rows, missing, results, window = [], ["(not queried)"], [], ""
for _attempt in range(24):  # ingestion: 1-2 min; the plugin exports every 10 s
    at = int(time.time())
    window, rows = collect(at)
    missing, results = evaluate(rows)
    if not missing and all(int(round(got)) == want for _l, want, got in results):
        break
    print(f"   waiting for CloudWatch metrics: missing={missing} mismatches="
          f"{[label for label, want, got in results if int(round(got)) != want][:4]}", flush=True)
    time.sleep(15)

lines = [f"runtime {runtime_id}  window {window} ending {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(at))} "
         f"(PromQL sum_over_time, delta series)"]
p = lines.append
p(f"{'metric':<34} {'stat':<5} {'labels':<80} {'value':>10}")
for r in sorted(rows, key=lambda r: (r["metric"], r["stat"], json.dumps(r["labels"], sort_keys=True))):
    labels = ",".join(f"{k}={v}" for k, v in sorted(r["labels"].items()))
    value = f"{r['value']:.2f}" if r["metric"].endswith("duration") and r["stat"] == "sum" else f"{r['value']:.0f}"
    p(f"{r['metric']:<34} {r['stat']:<5} {labels[:80]:<80} {value:>10}")
p("")
p(f"{'cross-check (metrics vs spans of this session)':<62} {'spans':>10} {'metrics':>10}")
for label, want, got in results:
    p(f"{label[:62]:<62} {want:>10} {got:>10.0f}  {'OK' if int(round(got)) == want else 'MISMATCH'}")
p(f"missing metrics: {missing or 'none'}")
p(f"Query Studio (PromQL): https://{REGION}.console.aws.amazon.com/cloudwatch/home?region={REGION}#query-studio")
p(f'  e.g. sum by ("gen_ai.tool.name") (sum_over_time({{"dsh.agent.tool.calls", {SEL}}}[1h]))')
report = "\n".join(lines)
print("\n".join("   " + line for line in lines))
open(f"{out_dir}/metrics.txt", "w").write(report + "\n")
json.dump({"window": window, "rows": rows, "checks": results}, open(f"{out_dir}/metrics.json", "w"), indent=1)
if missing or any(int(round(got)) != want for _l, want, got in results):
    sys.exit("FAIL: CloudWatch metrics missing or not consistent with the spans of this run")
print("   METRICS OK")

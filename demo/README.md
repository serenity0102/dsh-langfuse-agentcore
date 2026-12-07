# demo/ — end-to-end verification

Purpose: prove the DSH marketing agent on AgentCore Runtime traces into self-hosted Langfuse, and (dual export) into
AgentCore Observability — spans AND OTLP metrics.
Boundaries: no infra or agent code here — only the demo prompts and check scripts.

| File | Role |
|---|---|
| `prompt-marketing.txt` | All demo prompts, one per turn, separated by a line `---` (`#` lines are comments). Edit this file to change what the demo asks — no need to open the scripts. `run-e2e-observability.sh` sends them in order in one session (`TURNS=n` = first n) |
| `prompts.py` | `count` / `get <n>` helper that reads `prompt-marketing.txt` for the scripts |
| `run-e2e-observability.sh` | Main demo / check over a multi-turn session (`CW_OBSERVABILITY=on`, `TRACING_MODE=plugin`): one invocation per prompt in ONE AgentCore session (`TURNS=n` = first n, `TURNS=1` = single-turn run; `SID=<id>` continues a session; `RUNTIME_NAME=<name>`, default `dshmarketing`), then Langfuse (`check-session.py`: 2 traces per turn under the sessionId), AgentCore Observability + span-level parity (`check-observability.py`), and metrics (`check-metrics.py`; skipped when `SID` is given). Exit != 0 if any turn fails, either backend misses a container span, or a metric is missing / disagrees with the spans. Writes its results to `out-observability/` (created at run time, not in the repo) |
| `invoke.py` | `<runtime_name> <session_id> <prompt_file>`: invokes the AgentCore runtime by name with boto3 (`invoke_agent_runtime`, SigV4), prints the JSON response — no agentcore CLI needed (used by `run-e2e-observability.sh`) |
| `check-session.py` | `<session_id> <expected_count>`: polls `/api/public/traces?sessionId=` until all traces are ingested, lists them in order (used by `run-e2e-observability.sh`) |
| `check-observability.py` | `<session_id> <span_log_group> <out_dir>`: Langfuse public API vs CloudWatch Logs Insights (runtime log group, stream `spans`), compared by span id; prints a side-by-side table (span names, traces, session ids, content, LLM spans, tokens, ADOT log records) + console links; writes `langfuse.json`, `cloudwatch.json`, `parity.txt` |
| `check-metrics.py` | `<runtime_id> <start_epoch> <out_dir> [turns]`: CloudWatch OTLP metrics via PromQL (`POST /api/v1/query`, SigV4 `monitoring`; OTLP metrics are not in `ListMetrics`) over `[start, now]` with `sum_over_time` (delta series), filtered by `@resource.cloud.resource_id`; prints name/stat/labels/value for every catalog metric (`../agent/README.md` "Metrics") + the plugin `gen_ai.*` metrics, and cross-checks them against `cloudwatch.json` of `check-observability.py` (LLM calls = chat spans, tokens in/out/cache = span attributes, tool calls by name = `execute_tool` spans, steps = `react step` spans, jobs, invocations = turns; tolerance 0). Writes `metrics.txt`, `metrics.json`. Assumes no other session on the runtime in the window |
| `check-trace.py` | Standalone single-trace check (run via `asm-exec` with the Langfuse keys): `--session <id>` (plugin, default) or `--trace <id>` (adapter) polls the Langfuse public API until the trace is ingested and stable, then summarises observations/tokens/tools |

Run: `./demo/run-e2e-observability.sh` (all prompts) or `TURNS=1 ./demo/run-e2e-observability.sh` (single turn).
Conventions: region us-east-1 pinned; Langfuse keys are injected by `asm-exec` and never printed; never write secret values into files or logs.

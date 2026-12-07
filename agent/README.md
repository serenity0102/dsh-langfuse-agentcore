# agent/ — DSH marketing agent on AgentCore Runtime

## Purpose
An advertising / performance-marketing agent that runs **DeepSeek Harness (DSH)**
(`deepseek-harness-sdk==0.2.3a3`) inside **Amazon Bedrock AgentCore Runtime**. It uses
**Claude Opus 5.5 on Amazon Bedrock** (`us.anthropic.claude-opus-5-5`, us-east-1) as the model,
and traces every invocation to a **self-hosted Langfuse** and (since 2026-12-04, `CW_OBSERVABILITY=on`) to
**AgentCore Observability** (CloudWatch GenAI Observability / X-Ray Transaction Search) with the same spans.
Langfuse tracing is selected by `TRACING_MODE`:
`plugin` (**default, deployed on AgentCore**: `@loongsuite/dsh-plugin@0.1.3` injected into DSH, OTLP GenAI spans);
`adapter` (fallback / first version: Langfuse Python SDK v3 mapping SDK notifications); or `off`.

```
caller --SigV4--> AgentCore Runtime (arm64 microVM, container)
                   └─ main.py (BedrockAgentCoreApp, :8080)
                       ├─ DeepSeekHarness  --stdio JSON-RPC-->  bundled `dsh --profile sdk`
                       │      ├─ pi-ai amazon-bedrock route --SigV4--> Bedrock Opus 5.5 (execution role)
                       │      ├─ [plugin] @loongsuite/dsh-plugin --OTLP/HTTP--> Langfuse  (key only in dsh child env)
                       │      └─ [CW on] cw-export glue: 2nd BatchSpanProcessor --OTLP--> 127.0.0.1 relay (below)
                       ├─ [CW on] ADOT (opentelemetry-instrument) --SigV4--> X-Ray OTLP + CloudWatch Logs OTLP
                       │      └─ + Langfuse OTLP exporter on the same TracerProvider (Python spans -> Langfuse too)
                       ├─ [CW on] cw_observability relay 127.0.0.1:<random>/<token> --SigV4--> X-Ray / CloudWatch metrics
                       └─ [adapter, fallback] tracing.py --OTLP/HTTP--> Langfuse  (keys from Secrets Manager)
```

## Boundaries
- Scope is this directory only. Langfuse infrastructure lives in `../infra/` (separate owner).
- `app/dshmarketing/` is the container build context: application code, DSH patch, seed data.
- Deployment is CloudFormation via one script, `01-deploy-agent.sh`: step 1 builds the image (`ecr-stack.yaml` +
  docker buildx arm64 + push), step 2 creates the runtime (`agent-stack.yaml`: least-privilege role + runtime, pinned
  to the image digest). `99-teardown-agent.sh` deletes both stacks.
  The agentcore CLI is not needed (it remains a quick-start option, see `DEPLOY-NOTES.md`).
- The agent's bash/file tools act only inside the container (`/tmp/dsh/workspace`), but they can
  reach the network and the role credentials (AgentCore metadata service), so the execution role is
  kept least-privilege: Bedrock Opus 5.5 only + read of one secret.

## Layout
| Path | What |
|---|---|
| `app/dshmarketing/main.py` | Entrypoint. Payload `{"prompt", "session_id"?}`; one DSH runtime per container (lazy, reused); returns `final_response`, `finish_reason`, `session_id`, `trace_id` (null in plugin mode), `tracing` (mode), plus `plan_markdown` when `output/marketing_plan.md` was written |
| `app/dshmarketing/cw_observability.py` | `CW_OBSERVABILITY` switch: ADOT env scrub for the dsh child, loopback SigV4 relay (DSH spans/metrics -> X-Ray / CloudWatch), session attributes + Langfuse copy of the Python spans, spans for DSH notifications the plugin ignores |
| `app/dshmarketing/cw_metrics.py` | `CW_OBSERVABILITY=on`: agent metrics from the DSH notification stream (private MeterProvider -> relay -> CloudWatch OTLP metrics, delta) |
| `app/dshmarketing/otel-switch.sh` | Container ENTRYPOINT: drops `opentelemetry-instrument` from the CMD when `CW_OBSERVABILITY=off` |
| `app/dshmarketing/dsh/cw-observability.patch.yml` | `cw-export` glue row (enabled only with the relay endpoint) |
| `app/dshmarketing/plugin_tracing.py` | `plugin` mode (default): Langfuse endpoint/auth -> dsh child env for the plugin row |
| `app/dshmarketing/tracing.py` | Shared config loader (`load_config()`, used by both modes) + `adapter` fallback mode: DSH notifications -> Langfuse trace `dsh-invocation` |
| `app/dshmarketing/dsh/langfuse-plugin.patch.yml` | Explicit `loongsuite-observability` (+ `langfuse-attrs`) config rows, env-driven |
| `app/dshmarketing/dsh/plugin-profile/` | Pinned plugin set (package.json + pnpm-lock.yaml + install.sh) baked into `/opt/dsh-home-template` at build time |
| `app/dshmarketing/aws_creds.py` | `credential_process` bridge so pi-ai sees the AgentCore role credentials |
| `app/dshmarketing/dsh/marketing.patch.yml` | DSH invocation patch: Bedrock route, default model, persona |
| `app/dshmarketing/seed/data/` | Sample dataset copied to the workspace at startup |
| `ecr-stack.yaml` | CloudFormation, step 1: ECR repository for the agent image |
| `agent-stack.yaml` | CloudFormation, step 2: execution role (least privilege) + `AWS::BedrockAgentCore::Runtime`; `ImageUri` (digest) required; env vars as parameters |
| `01-deploy-agent.sh` | Step 1 build image (ECR stack, `docker buildx` linux/arm64, push) -> step 2 create / update runtime (agent stack, image digest). `IMAGE_URI=` skips step 1 (CI) |
| `99-teardown-agent.sh` | Deletes the runtime stack, then the ECR stack (asks for the stack name) |
| `DEPLOY-NOTES.md` | Deploy: prerequisites, step 1 ECR + image, step 2 runtime, verify, teardown |

## Conventions / design decisions
- **Persona**: DSH `system-prompt` row `personaPrefix`, set in the patch file (the supported,
  deployment-wide way; it replaces the `sdk` profile's "You are a coding agent..." prefix). Chosen over
  a workspace `AGENTS.md` or a skill because the persona must apply to every prompt, not on demand.
- **Profile `sdk`** (full) works headless; `sdk-minimal` is not needed. Permission mode
  `danger-full-access` via `DSH_PERMISSION_MODE`: the container is the sandbox, and `workspace-write`
  uses approval `ask`, which would stall a headless run (no approval client). The OS-level DSH
  sandbox is therefore not used.
- **Model routing**: pi-ai `amazon-bedrock` catalog route (no API key). The installed catalog
  already lists `us.anthropic.claude-opus-5-5`, so no hand-declared model.
- **Privacy**: `DSH_TELEMETRY_DISABLED=1` (no DSH product telemetry to DeepSeek), session-log upload
  disabled, skill discovery isolated with `DSH_AGENTS_HOME`.
- **Tracing**: `TRACING_MODE` selects exactly one Langfuse tracer:
  `plugin` (default and deployed; the plugin row is explicitly `enabled: false` in every other mode), `adapter`
  (fallback, private `TracerProvider`), `off`. Both read secret `langfuse-demo/api-keys` (env `LANGFUSE_HOST/PUBLIC_KEY/SECRET_KEY`
  override); missing config -> warning + tracing disabled. Plugin mode: response `trace_id` is null, find the trace
  by `sessionId` (= AgentCore session id); content capture via `DSH_TRACE_CAPTURE_CONTENT` (demo `true`, use
  `false` in production: prompts, tool args/results and workspace content go to Langfuse). Details, privacy and
  egress notes: `app/dshmarketing/README.md`; the plugin set is pinned by version + integrity (`app/dshmarketing/dsh/plugin-profile/`).

## Run locally
Prerequisites (local only; the Docker build installs its own copies):
- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Node.js 22+ and **pnpm 10.28.2** on `PATH`. `install.sh` makes `dsh plugin install` call pnpm, so without it you get
  `spawn pnpm ENOENT ... pnpm was not found`. Install the same version the Dockerfile pins:
  `npm install -g --ignore-scripts pnpm@10.28.2 && pnpm --version` (expect `10.28.2`).
  After a failed run, `rm -rf /tmp/dshlocal-template` before retrying.
- AWS credentials with Bedrock access to `us.anthropic.claude-opus-5-5` (us-east-1)

```bash
cd app/dshmarketing && uv sync
# default plugin mode: build a local DSH home template once (pnpm 10.28.2 on PATH), see app/dshmarketing/README.md
dsh/plugin-profile/install.sh .venv/bin/dsh /tmp/dshlocal-template
DSH_ROOT=/tmp/dshlocal DSH_HOME_TEMPLATE=/tmp/dshlocal-template .venv/bin/python main.py   # TRACING_MODE=plugin, binds 127.0.0.1:8080
# fallback without the plugin template: DSH_ROOT=/tmp/dshlocal TRACING_MODE=adapter .venv/bin/python main.py
curl -s -X POST localhost:8080/invocations -H 'Content-Type: application/json' \
  -d '{"prompt":"Create a file hello.py that prints the 10th Fibonacci number, run it, and tell me the output."}'
```

## Deploy / invoke
```bash
./agent/01-deploy-agent.sh                      # from the repo root; ~2 min
python3 demo/invoke.py dshmarketing "<session-id, >= 33 chars>" <prompt-file>   # SigV4 invoke via boto3
./demo/run-e2e-observability.sh                 # end-to-end: AgentCore Observability + Langfuse
```
Prerequisites, parameters, verify, teardown and the CLI quick-start alternative: `DEPLOY-NOTES.md`.

## Dual export to AgentCore Observability (`CW_OBSERVABILITY=on|off`, default `on`)

Goal: Langfuse and AgentCore Observability show the **same** sessions, traces and spans from the container.
Independent of `TRACING_MODE`; full DSH parity needs `TRACING_MODE=plugin` (the CloudWatch copy hooks the plugin's
TracerProvider). Docs used: AgentCore observability configure / get-started, runtime IAM permissions, CloudWatch
OTLP endpoints (traces `https://xray.us-east-1.amazonaws.com/v1/traces`, SigV4 service `xray`; metrics
`https://monitoring.us-east-1.amazonaws.com/v1/metrics`, service `monitoring`; logs `https://logs.us-east-1.amazonaws.com/v1/logs`).

| Span source | -> AgentCore Observability (CloudWatch) | -> Langfuse |
|---|---|---|
| Python process (ADOT: `opentelemetry-instrument` + `aws-opentelemetry-distro==0.24.0`; Starlette/ASGI, botocore, requests/urllib3/httpx, logging correlation) | ADOT's own SigV4 export (spans -> runtime log group `spans` stream; logs -> `otel-rt-logs`) | `cw_observability.install_python_langfuse_export()`: 2nd processor + OTLP exporter on the same ADOT TracerProvider (plugin mode) |
| DSH Node (`@loongsuite/dsh-plugin`: ENTRY/AGENT/STEP/LLM/TOOL) | first-party glue `cw-export`: 2nd BatchSpanProcessor -> loopback relay -> SigV4 -> X-Ray OTLP | the plugin's own exporter (unchanged endpoint/auth) |
| DSH notifications the plugin ignores (system/message, assistant/attempt, request/context, job/*, session.status, ...) | `DshEventSpans`: Python spans `dsh.event <type>` under the invocation span | same Python fan-out |
| DSH GenAI metrics (token usage, operation duration) | plugin metrics -> relay -> CloudWatch OTLP metrics (PromQL) | n/a (Langfuse has no OTLP metrics ingest; it derives tokens/latency from GENERATION spans) |
| Agent metrics (`cw_metrics.py`, see "Metrics" below) | private MeterProvider -> relay -> CloudWatch OTLP metrics (PromQL) | n/a |

Same span objects are exported twice, so trace/span ids are identical in both backends. Every span carries
`session.id` (AgentCore convention) + `langfuse.session.id` + `langfuse.trace.tags` (Python: `_SessionAttributes`
+ `tag_current_span`; Node: `langfuse-attrs` now also sets `session.id`). `demo/run-e2e-observability.sh` checks it.

**Why dual span processors and not an in-container collector.** Fewest new parts: no new binary or third-party
package (the Node glue reuses the lockfile-pinned `@opentelemetry/exporter-trace-otlp-proto` 0.221.0 /
`sdk-trace-base` 2.10.0 already in the tree; `pnpm-lock.yaml` diff = only the first-party `file:` entry; the relay is
stdlib + botocore), no extra long-running process to supervise or start before ADOT's sitecustomize, and ADOT keeps
its native, supported AgentCore export path (agent-observability processors, span destination, logs). Each backend
fails independently. A collector would move the Langfuse key out of the dsh env (a security plus), at the cost of a
~100 MB binary, its config surface and process management; revisit it for production fleets.

**One trace per invocation: not feasible without fragile hacks.** The plugin starts its ENTRY span from
`ROOT_CONTEXT` (`coordinator.js`), and DSH 0.2.3a3 / its SDK has no trace-context propagation (no `traceparent` in
the JSON-RPC protocol). Re-parenting would need a monkeypatch of the third-party handler plus a per-turn side
channel, and it would change the Langfuse trace shape. So each invocation has two traces (`POST /invocations`
Python trace incl. `dsh.event *` spans; `enter_ai_application_system` DSH trace) correlated by `session.id`.

**Relay** (`cw_observability._Relay`): binds `127.0.0.1` only, random port, random per-process token in the URL path
(passed only in the dsh child env; DSH does not pass `DSH_*` vars to tool subprocesses, verified: bash sees 0),
forwards the unmodified OTLP protobuf, re-signs with the execution role (never forwards incoming headers; the
plugin's metrics exporter also carries the Langfuse Basic auth, which is dropped), adds AgentCore's span destination
headers (`x-aws-log-group`/`x-aws-log-stream` from `OTEL_EXPORTER_OTLP_TRACES_HEADERS`). Errors are rate-limited
warnings; the agent never fails because of export.

**Switch.** `CW_OBSERVABILITY=off` => `otel-switch.sh` runs plain `python -m main` (no ADOT in the process), no
relay, no env scrub, `cw-export` row disabled, plugin `exportMetrics` false: the pre-2026-12-04 behaviour. The only
residual difference in Langfuse is one extra span attribute `session.id` (from `langfuse-attrs`).
The switch is our Dockerfile CMD/ENTRYPOINT (`opentelemetry-instrument` + `otel-switch.sh`), independent of the deploy
tool (the agentcore CLI's `enableOtel` only affects CodeZip builds).

**AgentCore-injected env (probed in the deployed runtime, PID 1, even with ADOT off):** `AGENT_OBSERVABILITY_ENABLED=true`,
`OTEL_PYTHON_DISTRO=aws_distro`, `OTEL_PYTHON_CONFIGURATOR=aws_configurator`, `OTEL_PYTHON_EXCLUDED_URLS=/ping`,
`OTEL_EXPORTER_OTLP_TIMEOUT`, `OTEL_EXPORTER_OTLP_{LOGS,TRACES}_HEADERS` (log group / streams), `OTEL_RESOURCE_ATTRIBUTES`
(`service.name=dshmarketing_dshmarketing.DEFAULT`, `aws.log.group.names`, `cloud.resource_id`, ...). We therefore do
not set these ourselves (setting `OTEL_RESOURCE_ATTRIBUTES` would also change the Langfuse resource attributes).
Only `OTEL_PYTHON_DISABLED_INSTRUMENTATIONS` is set (ADOT's default list minus `http,urllib3,requests`).

**Pitfalls (root causes, see `../history/005-*.md`).**
- `opentelemetry-instrument` works by prepending its `sitecustomize` dir to `PYTHONPATH`; ADOT then adds ~15
  `OTEL_*` defaults to `os.environ` (traces/logs endpoints, propagators, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`, ...).
  The DSH SDK starts the Node child with `os.environ.copy()`, so all of it reached the plugin, the agent's bash tool,
  and every Python the AWS SDK started for `credential_process`. Fixes: the profile runs `python -I aws_creds.py`
  (measured: ADOT boot 8.77 s -> 0.27 s per refresh, 271 -> 0 OTel modules, stdout still exactly the JSON), and with CW
  on the dsh child gets `PYTHONPATH` and every `OTEL_*` except the 4 AgentCore-injected ones blanked (the SDK merges
  env, so blank = removed; JS OTel treats empty as unset). The plugin's explicit config wins anyway; the scrub removes
  the doubt.
- `BatchSpanProcessor` exports only sampled spans while ADOT records/exports unsampled ones too: the Langfuse copy
  overrides `on_end` (like ADOT's `BatchUnsampledSpanProcessor`), otherwise the backends would diverge.
- The Langfuse key is only known after the first secret read, but that read is itself a span: the Python Langfuse
  exporter is registered at import time and buffers (bounded) until configured.

### Metrics -> AgentCore Observability (CloudWatch OTLP metrics, since 2026-12-04 runtime v5)
Path (only this one; no EMF, no log-derived metrics, nothing to Langfuse): OTel SDK -> OTLP/HTTP protobuf ->
`127.0.0.1` relay (same one the traces use) -> SigV4 `monitoring` -> `https://monitoring.us-east-1.amazonaws.com/v1/metrics`.
Sources: the plugin's GenAI metrics (Node) and `cw_metrics.py` (Python: its **own** MeterProvider + `OTLPMetricExporter`
pointed at `<relay>/v1/metrics`; ADOT's global MeterProvider keeps its `awsemf` default untouched and is not used).
Single source of truth = the DSH notification stream (`main.on_notification`, same as `DshEventSpans`) + the invocation.

| Metric | Type, unit | Labels | Source |
|---|---|---|---|
| `dsh.agent.invocations` | Counter `{invocation}` | `finish_reason`, `tracing.mode`, `error.type` (errors only) | invocation end |
| `dsh.agent.invocation.duration` | Histogram `s` | `finish_reason`, `tracing.mode` | DSH run wall time |
| `dsh.agent.turn.steps` | Histogram `{step}` | `finish_reason` (turn/end reason kind) | step/start per turn/end |
| `dsh.agent.tool.calls` | Counter `{call}` | `gen_ai.tool.name`, `error`=true/false | tool/call + tool/result |
| `dsh.agent.tool.duration` | Histogram `s` | `gen_ai.tool.name` | tool/call -> tool/result |
| `dsh.agent.llm.attempt_failures` | Counter `{attempt}` | `gen_ai.request.model`, `error.type` | assistant/attempt |
| `dsh.agent.llm.cache.tokens` | Counter `{token}` | `gen_ai.request.model`, `gen_ai.token.type`=cache_read/cache_creation | assistant/message usage (the plugin's token metric has only input/output) |
| `dsh.agent.job.duration` | Histogram `s` | `job.kind`, `job.status` | job/settled `finishedAt-startedAt` |
| `dsh.observability.export.errors` | Counter `{error}` | `signal`=traces/metrics | relay: HTTP errors + OTLP partial rejections |
| `gen_ai.client.token.usage` (plugin) | Histogram `{token}` | `gen_ai.token.type`=input (incl. cache)/output, model, provider, operation | per LLM call |
| `gen_ai.client.operation.duration` (plugin) | Histogram `s` | `gen_ai.operation.name`=chat, model, provider | per LLM call |

Not emitted: context size (`request/context` carries only the static `contextWindow`).
- **Labels**: low cardinality only (never session id, trace id, prompt; tool names collapse to `unknown` unless a short
  identifier). Resource attributes come from AgentCore's `OTEL_RESOURCE_ATTRIBUTES` (`service.name`, `cloud.resource_id`
  = runtime endpoint ARN, ...) and appear as `@resource.*` PromQL labels; the Python SDK adds a per-process
  `service.instance.id` (one series set per microVM, standard OTel identity for delta streams).
- **Temporality: delta** for both sources (plugin via `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta` in the dsh
  child). Every microVM reports `host.name=localhost` and pid ~20, so cumulative plugin series of different sessions
  would interleave (`../history/007-*.md`). Query delta series with `sum_over_time` (histograms: `histogram_count` /
  `histogram_sum` / `histogram_quantile` of it), not `rate`/`increase`. Histograms: exponential (native) buckets.
- **Export**: every 10 s (demo; 60 s is the CloudWatch recommendation for cost) + `force_flush` at the end of every
  invocation (bounded by a 5 s exporter timeout), max 1,000 data points per request (endpoint limit).
- **Switch**: follows `CW_OBSERVABILITY` — `off` => no MeterProvider, no relay, plugin `exportMetrics` false. Metric
  errors never fail the agent (all mapping in try/except; exporter failures only log).
- **Where to look** (OTLP metrics live in the CloudWatch **OpenTelemetry metrics store**: PromQL only, not `ListMetrics` /
  classic namespaces): console CloudWatch -> **Query Studio** -> PromQL, e.g.
  `sum by ("gen_ai.tool.name") (sum_over_time({"dsh.agent.tool.calls", "@resource.cloud.resource_id"=~".*<runtime-id>.*"}[1h]))`,
  `histogram_quantile(0.95, sum_over_time({"gen_ai.client.operation.duration"}[1h]))`;
  API: `POST https://monitoring.us-east-1.amazonaws.com/api/v1/query` (SigV4 `monitoring`; needs
  `cloudwatch:GetMetricData` + `cloudwatch:ListMetrics`), as in `../demo/check-metrics.py`. Ingestion delay ~1 min.
- **Trace correlation**: no session label by design; per-session numbers come from the traces. The Python SDK attaches
  trace-based exemplars to measurements recorded inside a sampled span (whether CloudWatch surfaces them is not verified).

**IAM (`agent-stack.yaml`, execution role).** `xray:PutTraceSegments`, `xray:PutTelemetryRecords` (X-Ray OTLP
endpoint) and `cloudwatch:PutMetricData` (the only action the OTLP metrics endpoint needs, per the CloudWatch OTel docs;
no resource scoping exists — re-checked 2026-12-04); `logs:CreateLogGroup/CreateLogStream/PutLogEvents/DescribeLogStreams/PutResourcePolicy`
only on `/aws/bedrock-agentcore/runtimes/<RuntimeName>-*`. `PutResourcePolicy` is required: at runtime create/update
AgentCore uses the role to add the log-group policy that lets X-Ray deliver spans into the runtime log group (without it
spans land in `aws/spans`).

**Privacy.** With `DSH_TRACE_CAPTURE_CONTENT=true` (demo) prompts, tool args/results and the system prompt now also go
to CloudWatch (runtime log group, `spans` stream) — scope log-group access accordingly, or set `false` in production.
Platform-only data (the AgentCore service's own `AgentCore.Runtime.Invoke` span/metrics) exists only in CloudWatch;
Langfuse-only features (scores, evals, prompt management) only in Langfuse.

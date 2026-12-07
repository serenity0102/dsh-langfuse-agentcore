# app/dshmarketing — container build context

Purpose: the AgentCore Runtime application (HTTP protocol, port 8080) that drives DeepSeek Harness.

Boundaries: only what goes into the image lives here. Project-level docs: `../../README.md`.

| File | Role |
|---|---|
| `main.py` | `@app.entrypoint`; harness lifecycle, session continue/resume, tracing-mode switch, response shape |
| `plugin_tracing.py` | `plugin` mode (default, deployed): builds the dsh-child env (Langfuse endpoint/auth) for the plugin row |
| `tracing.py` | `load_config()` shared by both modes; `adapter` fallback mode: Langfuse v3 mapping of DSH `session.event` notifications |
| `aws_creds.py` | AWS `credential_process` bridge (pi-ai needs an env-visible credential source); runs as `python -I` so ADOT is never loaded there |
| `cw_observability.py` | `CW_OBSERVABILITY` (default `on`): dual export to AgentCore Observability — ADOT env scrub for the dsh child, loopback SigV4 relay (DSH spans -> X-Ray, DSH + agent metrics -> CloudWatch OTLP metrics, partial-success aware), Python spans -> Langfuse, session attributes, `dsh.event *` spans |
| `cw_metrics.py` | `CW_OBSERVABILITY=on` only: agent metrics (invocations, steps, tools, jobs, cache tokens, export errors) from the DSH notification stream; private MeterProvider, OTLP delta -> relay -> CloudWatch OTLP metrics (PromQL). Catalog: `../../README.md` "Metrics" |
| `otel-switch.sh` | ENTRYPOINT: `CW_OBSERVABILITY=off` drops `opentelemetry-instrument` from the CMD |
| `dsh/cw-observability.patch.yml` | `cw-export` glue row, enabled only when the relay endpoint is set |
| `dsh/marketing.patch.yml` | DSH patch layered over the shipped `sdk` profile (Bedrock route, persona) |
| `dsh/langfuse-plugin.patch.yml` | Explicit `loongsuite-observability` + `langfuse-attrs` rows (env-driven via `!!js`) |
| `dsh/plugin-profile/` | Pinned DSH plugin set: `package.json` (exact versions + pnpm overrides), `pnpm-lock.yaml`, `install.sh`, first-party `langfuse-attrs/` |
| `seed/` | Copied into `$DSH_ROOT/workspace` (default `/tmp/dsh/workspace`) at first invocation |
| `Dockerfile` | linux/arm64, multi-stage: Node + pnpm only in the `dsh-plugins` build stage; `CMD ["opentelemetry-instrument", "python", "-m", "main"]` behind `otel-switch.sh` |

## Tracing modes (`TRACING_MODE`)
Exactly one tracer is active. `plugin` is the default and is what runs on AgentCore Runtime `dshmarketing`
(stack parameter `TracingMode=plugin` in `../../agent-stack.yaml`, deployed and verified, see `../../DEPLOY-NOTES.md`).
`adapter` is the first version, kept as a fallback (e.g. if the plugin breaks on a DSH upgrade).

| Mode | What traces | Response `trace_id` | Langfuse trace |
|---|---|---|---|
| `plugin` (default, deployed) | `@loongsuite/dsh-plugin@0.1.3` inside the DSH Node process, OTLP/HTTP protobuf | `null` (find by `sessionId`) | `enter_ai_application_system` -> `invoke_agent` (AGENT) -> `react step` -> `chat <model>` (GENERATION) / tool (TOOL) |
| `adapter` (fallback) | `tracing.py` in Python (Langfuse SDK v3) | 32-hex id | `dsh-invocation` -> `model-step t.s` (GENERATION) / `tool:<name>` (TOOL) / `turn-end` (EVENT) |
| `off` | nothing | `null` | none |

Every response carries `"tracing": "<mode>"`. An unknown value logs a warning and means `off`.

Plugin mode details:
- The plugin set is installed at **build time** into `/opt/dsh-home-template` (frozen lockfile, `--ignore-scripts`,
  reviewed integrity checked by `install.sh`); `main.py` copies it into `DSH_HOME` at startup. No npm at runtime.
- `dsh/langfuse-plugin.patch.yml` is added whenever the plugin is installed, in **every** mode: outside plugin mode
  (or with missing Langfuse config) it resolves to `enabled: false`, so the plugin never falls back to its default
  `http://localhost:4318` exporter.
- Langfuse keys are read by Python (same secret / `LANGFUSE_*` env as adapter mode) and passed **only** in the dsh
  child env as `DSH_LANGFUSE_OTLP_TRACES_ENDPOINT` (`<host>/api/public/otel/v1/traces`) and
  `DSH_LANGFUSE_OTLP_AUTHORIZATION` (`Basic base64(pk:sk)`), consumed by `!!js process.env...` in the plugin row.
  Not written to files/patches/stack parameters/logs; generic `OTEL_EXPORTER_OTLP_*` vars are not used. Verified: the
  agent's bash tool does not see `DSH_LANGFUSE_OTLP_AUTHORIZATION` (DSH does not pass it to tool subprocesses).
- Metrics never go to Langfuse (its OTLP endpoint ingests traces only). With `CW_OBSERVABILITY=on` the plugin's GenAI
  metrics go to the loopback relay -> CloudWatch OTLP metrics; otherwise `exportMetrics` resolves to false.
- With `CW_OBSERVABILITY=on` the same plugin spans are also copied to AgentCore Observability by the `cw-export` glue
  (second BatchSpanProcessor); the Langfuse endpoint/headers of the plugin row are unchanged.
- Session: the DSH session id = AgentCore session id. Langfuse maps `sessionId`/tags only from span attributes, so
  `dsh/plugin-profile/langfuse-attrs` copies `gen_ai.session.id` -> `langfuse.session.id` and adds
  `langfuse.trace.tags`.
- The Langfuse config is read once when the DSH runtime starts (adapter mode re-checks a missing secret every 5 min).

### Privacy: content capture
`DSH_TRACE_CAPTURE_CONTENT=true` (demo default) sends the user prompt, assistant output, model input messages
(including DSH runtime context and in-turn tool results), tool definitions, tool arguments and tool results to Langfuse.
Tool results contain whatever the agent read or printed in the workspace (files, command output), so anything sensitive
the agent touches ends up in Langfuse. For production set `DSH_TRACE_CAPTURE_CONTENT=false` (structure, timings, model,
token usage and tool names are still exported). Exported regardless: `dsh.session.cwd`, `host.name`, process id in
`service.instance.id`.

### Network egress
The plugin runs in the same Node process that holds the IAM role credentials (via `credential_process`) and the
workspace. The plugin and its dependency tree are pinned and reviewed (`dsh/plugin-profile/`);
as defense in depth for production, run the runtime in VPC network mode with egress restricted to the Langfuse host and
the required AWS endpoints (Bedrock, Secrets Manager, STS).

## Environment variables (all optional)

| Variable | Default | Meaning |
|---|---|---|
| `TRACING_MODE` | `plugin` | `plugin` \| `adapter` \| `off` |
| `CW_OBSERVABILITY` | `on` | `on` \| `off`: ADOT + copy of every container span to AgentCore Observability (see `../../README.md`) |
| `OTEL_PYTHON_DISABLED_INSTRUMENTATIONS` | ADOT default | set in `../../agent-stack.yaml` to ADOT's default minus `http,urllib3,requests` |
| `DSH_TRACE_CAPTURE_CONTENT` | `true` | Plugin mode: export prompts/outputs/tool args+results (`false` for production) |
| `DSH_HOME_TEMPLATE` | `/opt/dsh-home-template` | Pre-installed DSH home copied into `DSH_HOME` at startup |
| `DSH_ROOT` | `/tmp/dsh` | Writable root for `home/` (DSH home) and `workspace/` |
| `DSH_MODEL` | `us.anthropic.claude-opus-5-5` | Bedrock model / inference profile id |
| `DSH_BEDROCK_REGION` | `us-east-1` | Bedrock region (not inherited from `AWS_REGION`) |
| `LANGFUSE_SECRET_ID` | `langfuse-demo/api-keys` | Secret JSON `{"host","public_key","secret_key"}` (us-east-1), both modes |
| `LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | unset | Override secret fields, both modes |

## Local plugin-mode run
`dsh plugin` needs `pnpm` (10.28.2) on PATH; build a local template once, then point `DSH_HOME_TEMPLATE` at it:
```bash
dsh/plugin-profile/install.sh .venv/bin/dsh /tmp/dshlocal-template
DSH_ROOT=/tmp/dshlocal DSH_HOME_TEMPLATE=/tmp/dshlocal-template TRACING_MODE=plugin .venv/bin/python main.py
```
Updating the plugin set: edit `dsh/plugin-profile/package.json`, run `dsh plugin --profile sdk install --ignore-scripts`
in a scratch home, copy back `pnpm-lock.yaml`, and re-run the security review for any version change.

Conventions: Python 3.12, deps pinned in `uv.lock`, DSH plugins pinned in `dsh/plugin-profile/pnpm-lock.yaml`; keep
modules small; tracing must never fail a run.

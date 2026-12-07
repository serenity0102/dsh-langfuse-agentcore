/**
 * Second export path for the @loongsuite/dsh-plugin spans: AgentCore Observability (CloudWatch / X-Ray).
 * The plugin owns a private TracerProvider whose single BatchSpanProcessor exports to Langfuse. This glue adds a
 * separate BatchSpanProcessor + OTLP/HTTP protobuf exporter (same hoisted, lockfile-pinned OTel modules) and hands
 * it every span the plugin's processor receives. The copy goes to the Python relay on 127.0.0.1
 * (cw_observability.py), which SigV4-signs and forwards it to X-Ray. The Langfuse processor, exporter and config
 * are not modified, and this process holds no AWS signing code.
 */
import { BatchSpanProcessor } from '@opentelemetry/sdk-trace-base';
import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-proto';

export const name = 'cw-export';
const SCOPE = '@loongsuite/dsh-plugin';

export function apply(ctx, config = {}) {
  if (!config.endpoint) return;
  const ours = new BatchSpanProcessor(
    new OTLPTraceExporter({
      url: config.endpoint, // http://127.0.0.1:<port>/<per-process token>/v1/traces
      headers: {},
      compression: 'none',
      timeoutMillis: 10_000,
    }),
    { scheduledDelayMillis: 1_000, maxExportBatchSize: 100 },
  );
  const proto = BatchSpanProcessor.prototype;
  const previous = { onEnd: proto.onEnd, forceFlush: proto.forceFlush };
  proto.onEnd = function onEnd(span) {
    previous.onEnd.call(this, span);
    if (this === ours) return;
    try {
      if (span.instrumentationScope?.name === SCOPE) previous.onEnd.call(ours, span);
    } catch {
      // The copy must never affect Langfuse tracing or the agent.
    }
  };
  proto.forceFlush = function forceFlush() {
    const own = previous.forceFlush.call(this);
    if (this === ours) return own;
    return Promise.all([own, previous.forceFlush.call(ours).catch(() => {})]).then(() => undefined);
  };
  ctx.effect(() => () => {
    proto.onEnd = previous.onEnd;
    proto.forceFlush = previous.forceFlush;
    return ours.shutdown().catch(() => {});
  }, 'cw-export: restore BatchSpanProcessor hooks, flush the CloudWatch copy');
}

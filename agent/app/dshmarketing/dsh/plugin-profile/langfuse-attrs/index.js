/**
 * Langfuse (3.x) maps a trace's sessionId and tags only from span attributes (`langfuse.session.id`,
 * `langfuse.trace.tags`), not from resource attributes or the GenAI `gen_ai.session.id` that
 * @loongsuite/dsh-plugin sets. The plugin owns a private TracerProvider, so this adds the public
 * SpanProcessor `onEnding` hook (span still mutable) to the BatchSpanProcessor class the plugin uses
 * (same hoisted, lockfile-pinned module) and annotates only that plugin's spans. It also sets `session.id`
 * (AgentCore / CloudWatch GenAI Observability session key) so both export copies carry the same session ids.
 */
import { BatchSpanProcessor } from '@opentelemetry/sdk-trace-base';

export const name = 'langfuse-attrs';
const SCOPE = '@loongsuite/dsh-plugin';

export function apply(ctx, config = {}) {
  const tags = Array.isArray(config.tags) ? config.tags.map(String) : [];
  const previous = BatchSpanProcessor.prototype.onEnding;
  BatchSpanProcessor.prototype.onEnding = function onEnding(span) {
    try {
      if (span.instrumentationScope?.name === SCOPE) {
        const sessionId = span.attributes['gen_ai.session.id'];
        if (sessionId !== undefined) {
          span.setAttribute('langfuse.session.id', String(sessionId));
          // AgentCore Observability / CloudWatch GenAI session key (cw-export sends the same span object there).
          if (span.attributes['session.id'] === undefined) span.setAttribute('session.id', String(sessionId));
        }
        if (tags.length > 0) span.setAttribute('langfuse.trace.tags', tags);
      }
    } catch {
      // Annotation must never affect tracing or the agent.
    }
    previous?.call(this, span);
  };
  ctx.effect(() => () => {
    BatchSpanProcessor.prototype.onEnding = previous;
  }, 'langfuse-attrs: restore BatchSpanProcessor.onEnding');
}

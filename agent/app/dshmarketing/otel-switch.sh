#!/bin/sh
# Container entrypoint: CW_OBSERVABILITY=off runs the CMD without its leading `opentelemetry-instrument`
# (no ADOT in the process => exactly the pre-ADOT behaviour). Anything else runs the CMD as is.
if [ "${CW_OBSERVABILITY:-on}" = "off" ] && [ "${1:-}" = "opentelemetry-instrument" ]; then
  shift
fi
exec "$@"

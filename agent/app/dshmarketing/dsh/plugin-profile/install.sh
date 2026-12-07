#!/bin/sh
# Build-time install of the DSH plugins into a DSH home template (no npm access at runtime).
# Usage: install.sh <dsh-executable> <template-home>     (needs pnpm on PATH)
# Installs exactly what package.json + pnpm-lock.yaml pin (frozen, no lifecycle scripts) and checks the
# reviewed integrity of the two LoongSuite packages.
set -eu
DSH="$1"
export DSH_HOME="$2" DSH_TELEMETRY_DISABLED=1
HERE="$(cd "$(dirname "$0")" && pwd)"
PROFILE="$DSH_HOME/profiles/sdk"

for sri in \
  'sha512-eXS592OYs3G8P1S3c8ICXK2wsSQtrF+A45lNDMSWs/AjA60x5l9CQx4LbpDttpnLKhCTkxspSMrAMrr+8TqLNA==' \
  'sha512-lkZJ+p7ODJATbIDvcyYJ4xJRIl3gLxzKnwSR8pR5zSV+72GpPJq1GM7vU3S0aoSsAb/9onkBh05TfKhV8wW29w=='; do
  grep -qF "$sri" "$HERE/pnpm-lock.yaml" || { echo "reviewed integrity $sri missing from pnpm-lock.yaml" >&2; exit 1; }
done

"$DSH" plugin --profile sdk --version >/dev/null   # initializes the profile skeleton
cp "$HERE/package.json" "$HERE/pnpm-lock.yaml" "$PROFILE/"
cp -R "$HERE/langfuse-attrs" "$HERE/cw-export" "$PROFILE/"   # first-party glue plugins (file: dependencies)
"$DSH" plugin --profile sdk install --frozen-lockfile --ignore-scripts
CONFIG="$("$DSH" --profile sdk --dump-config)"
for id in loongsuite-observability langfuse-attrs cw-export; do
  echo "$CONFIG" | grep -q "^- id: $id\$" || { echo "plugin row $id missing from composed profile" >&2; exit 1; }
done
rm -rf "$PROFILE/.plugin-manager"   # install logs only
echo "DSH plugins installed into $PROFILE"

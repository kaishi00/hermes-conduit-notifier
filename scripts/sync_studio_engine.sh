#!/usr/bin/env bash
# Copies Studio's engine for a Hermes host into the plugin (studio_engine/), built from a Conduit for desktop
# checkout: scripts/sync_studio_engine.sh ../hermes-conduit-desktop
# The desktop's `pnpm build:host` makes it (src/host); studio_engine/SOURCE.json names the commit it came from.
set -euo pipefail
desktop="${1:?give the path of a hermes-conduit-desktop checkout}"
here="$(cd "$(dirname "$0")/.." && pwd)"
(cd "$desktop" && pnpm build:host >/dev/null)
cp "$desktop/out/host/studio-engine.mjs" "$here/studio_engine/studio-engine.mjs"
commit="$(git -C "$desktop" rev-parse HEAD)"
sha="$(sha256sum "$here/studio_engine/studio-engine.mjs" | cut -d' ' -f1)"
printf '{\n  "desktop_commit": "%s",\n  "sha256": "%s"\n}\n' "$commit" "$sha" > "$here/studio_engine/SOURCE.json"
echo "studio_engine/studio-engine.mjs from desktop $commit"

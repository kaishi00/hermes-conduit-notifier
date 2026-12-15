# Studio's engine on a Hermes host

`studio-engine.mjs` is Conduit for desktop's own Studio engine built for plain
Node 20+ (hermes-conduit-desktop's `src/host`, `pnpm build:host`), so a film a
bot makes on this host gets its cuts with the person's computer off
(Conduit Studio on iPhone, stage 3). `dashboard/api/studio_engine.py` starts it
and is its only link, over stdin and stdout; it opens no port.

Don't edit it here: change the desktop's `src/host` or `src/main/studio`, then
run `scripts/sync_studio_engine.sh <desktop checkout>`, which rebuilds it and
writes `SOURCE.json` (the desktop commit and the file's SHA-256).

### New and improved

- **Conduit Canvas (`conduit_canvas`):** Added an authoritative, versioned vector canvas store (`canvas_store.py`), shared zero-dependency ELK-compatible SVG runtime (`canvas/runtime.js` + `canvas/canvas-schema.json`), live SSE stream (`GET /canvas/{id}/stream`), named snapshots, undo/redo, 2x PNG raster upload, Live Page export, and vision-inspect handoff (`inspect: true`).
- **Concurrent dual-model canvas steering:** Live Voice Mode 2 (`voice.speech_server.own_model: true`) and Hermes now edit the same canvas concurrently with element-level auto-rebase and yield-queued steering (`session.steer` into running Hermes turns, optional background `auto_enrich` when idle, and yield-buffered `pending_notes` into `_LocalLiveOwnModel`).

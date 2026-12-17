### New and improved

- **Live card frame history ring (`live-card-frames`)**: `conduit_show` now keeps a bounded host-side ring (up to 12 frames per live card, 200 live cards, 7-day retention) under `<hermes_home>/cache/conduit-live-frames/` for `live` `media` and `composed` cards with gateway-local screenshots, surviving in-place file overwrites and served through the existing authenticated `/api/media` endpoint. Attached as `frames` once two or more frames exist for Conduits advertising `live-card-frames`.

### Fixes

- **Windows home-relative backslash paths in card `media-uri`**: `MEDIA:~\screenshots\shot.png` and `~\screenshots\shot.png` now normalize to `MEDIA:~/screenshots/shot.png` (while still rejecting `..` traversal).
- **Length-specific note for overlong local `media-uri`**: local image paths exceeding the schema URL length limit now report `over <limit> characters` instead of a generic format-mismatch note.

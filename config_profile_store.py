"""Provider-supplied Conduit Configuration Profile and client version tracking.

A host operator or managed Hermes provider (such as a household Farm) can ship
a Configuration Profile describing opinionated default settings and/or enforced
settings for Conduit clients (iPhone, iPad, and Desktop). Conduit fetches this
profile when a dashboard is added and re-checks it at regular intervals,
applying defaults and enforced values, notifying the user of discrepancies, and
reporting its applied profile version back here for server-side observability.

Discovery order for the provider profile (most specific wins; host-controlled):
1. ``CONDUIT_PUSH_CONFIG_PROFILE`` environment variable (path to a JSON or YAML
   file).
2. ``<profile_home>/conduit-config-profile.json`` (or ``.yaml`` / ``.yml``).
3. ``<root_home>/conduit-config-profile.json`` (or ``.yaml`` / ``.yml``).
4. ``plugins.entries.conduit_push.settings.config_profile`` in
   ``<root_home>/config.yaml`` (either an inline mapping or a file path).

Client reports are kept in ``<profile_home>/conduit-config-profile-clients.json``
beside the other per-profile Conduit state files. This module imports nothing
from the plugin package so the dashboard API can load it by path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # non-Windows
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

PROFILE_ENV_VAR = "CONDUIT_PUSH_CONFIG_PROFILE"
PROFILE_FILENAMES = (
    "conduit-config-profile.json",
    "conduit-config-profile.yaml",
    "conduit-config-profile.yml",
)
CLIENTS_FILE_NAME = "conduit-config-profile-clients.json"
STORE_VERSION = 1

DEFAULT_REFRESH_INTERVAL_S = 3600
MIN_REFRESH_INTERVAL_S = 300
MAX_REFRESH_INTERVAL_S = 86400

MAX_PROFILE_BYTES = 128 * 1024
MAX_SETTINGS_PER_SECTION = 120
MAX_LIST_ITEMS = 40
MAX_STRING_VALUE_CHARS = 2048
MAX_METADATA_ENTRIES = 20
MAX_CLIENTS = 64
MAX_DISCREPANCIES = 64
MAX_REPORT_KEYS = 120
CLIENT_TTL_S = 60 * 24 * 3600

VALID_PLATFORMS = ("ios", "desktop", "macos", "windows", "linux", "other")
VALID_STATUSES = ("applied", "up_to_date", "discrepancies", "error")
VALID_DISCREPANCY_MODES = ("enforced", "default")
VALID_DISCREPANCY_ACTIONS = ("reapplied", "detected", "kept")

_KEY_RE = re.compile(r"^[a-z][a-z0-9_.]{0,95}\Z")
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_INSTALLATION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_SENSITIVE_KEY_RE = re.compile(r"(^|[._])(api_key|key|token|secret|password)\Z", re.IGNORECASE)
REDACTED_VALUE = "••••"

_thread_lock = threading.Lock()


class ConfigProfileError(ValueError):
    """A malformed profile or client report."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def is_sensitive_key(key: str) -> bool:
    """True when a setting key holds a credential or secret that must not be
    echoed in discrepancy summaries, logs, or status views."""
    return bool(_SENSITIVE_KEY_RE.search(key))


def redact_value(key: str, value: Any) -> Any:
    if value is None:
        return None
    if is_sensitive_key(key):
        return REDACTED_VALUE if str(value) != "" else ""
    return value


def _root_home(home: Path) -> Path:
    """Resolve the root Hermes home (one level above profiles/<name> if scoped)."""
    path = Path(home)
    if path.parent.name == "profiles" and path.parent.parent.exists():
        return path.parent.parent
    return path


def _load_yaml_or_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size > MAX_PROFILE_BYTES:
            return None
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(raw)
        except Exception as exc:
            logger.warning("conduit_push: invalid JSON config profile %s: %s", path, exc)
            return None
    else:
        try:
            import yaml
            data = yaml.safe_load(raw)
        except Exception as exc:
            logger.warning("conduit_push: invalid YAML config profile %s: %s", path, exc)
            return None
    return data if isinstance(data, dict) else None


def _load_from_root_config(root: Path) -> Optional[dict[str, Any]]:
    cfg_path = root / "config.yaml"
    if not cfg_path.is_file():
        return None
    try:
        import yaml
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return None
    entries = plugins.get("entries")
    if not isinstance(entries, dict):
        return None
    entry = entries.get("conduit_push")
    if not isinstance(entry, dict):
        return None
    settings = entry.get("settings")
    if not isinstance(settings, dict):
        return None
    raw = settings.get("config_profile")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        return _load_yaml_or_json(Path(raw.strip()).expanduser())
    return None


def _resolve_setting_value(key: str, raw: Any, *, base_dir: Optional[Path] = None) -> tuple[bool, Any]:
    """Normalize one setting value. Returns ``(accepted, value)``.

    Host-authored profiles may supply ``{"value_file": "/path"}`` to load a
    secret or dynamic value from a host file without embedding it in the
    profile document. The file path itself is never returned to clients.
    Relative paths are resolved against ``base_dir`` (the profile file's
    directory or the Hermes root).
    """
    if isinstance(raw, dict):
        value_file = raw.get("value_file")
        if isinstance(value_file, str) and value_file.strip():
            file_path = Path(value_file.strip()).expanduser()
            if not file_path.is_absolute() and base_dir is not None:
                file_path = base_dir / file_path
            try:
                text = file_path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                logger.warning("conduit_push: config profile %s value_file unreadable: %s", key, exc)
                return False, None
            if len(text) > MAX_STRING_VALUE_CHARS:
                return False, None
            return True, text
        logger.warning("conduit_push: config profile key %r has unsupported mapping value; dropped", key)
        return False, None
    if isinstance(raw, bool):
        return True, raw
    if isinstance(raw, int):
        return True, raw
    if isinstance(raw, float):
        if raw != raw or raw in (float("inf"), float("-inf")):
            return False, None
        return True, raw
    if isinstance(raw, str):
        if len(raw) > MAX_STRING_VALUE_CHARS:
            return False, None
        return True, raw
    if isinstance(raw, list):
        if len(raw) > MAX_LIST_ITEMS:
            return False, None
        items: list[str] = []
        for item in raw:
            if not isinstance(item, str) or len(item) > MAX_STRING_VALUE_CHARS:
                return False, None
            items.append(item)
        return True, items
    return False, None


def _normalize_settings_map(raw: Any, *, base_dir: Optional[Path] = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if len(out) >= MAX_SETTINGS_PER_SECTION:
            break
        if not isinstance(k, str) or not _KEY_RE.match(k):
            logger.warning("conduit_push: config profile key %r is invalid; dropped", k)
            continue
        ok, resolved = _resolve_setting_value(k, v, base_dir=base_dir)
        if ok:
            out[k] = resolved
    return out


def _normalize_profile(raw: dict[str, Any], *, base_dir: Optional[Path] = None) -> dict[str, Any]:
    profile_id = raw.get("id")
    if not isinstance(profile_id, str) or not _ID_RE.match(profile_id.strip()):
        profile_id = "default"
    else:
        profile_id = profile_id.strip()

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        name = profile_id
    else:
        name = name.strip()[:80]

    provider = raw.get("provider")
    provider_str = provider.strip()[:64] if isinstance(provider, str) and provider.strip() else ""

    refresh_raw = raw.get("refresh_interval_seconds", DEFAULT_REFRESH_INTERVAL_S)
    try:
        refresh = int(refresh_raw)
    except (TypeError, ValueError):
        refresh = DEFAULT_REFRESH_INTERVAL_S
    refresh = max(MIN_REFRESH_INTERVAL_S, min(MAX_REFRESH_INTERVAL_S, refresh))

    defaults = _normalize_settings_map(raw.get("defaults"), base_dir=base_dir)
    enforced = _normalize_settings_map(raw.get("enforced"), base_dir=base_dir)
    # If a key is in both defaults and enforced, enforced wins.
    for key in enforced:
        defaults.pop(key, None)

    metadata: dict[str, str] = {}
    raw_meta = raw.get("metadata")
    if isinstance(raw_meta, dict):
        for mk, mv in raw_meta.items():
            if len(metadata) >= MAX_METADATA_ENTRIES:
                break
            if isinstance(mk, str) and _KEY_RE.match(mk) and isinstance(mv, str):
                metadata[mk] = mv.strip()[:300]

    raw_version = raw.get("version")
    if isinstance(raw_version, (int, float)) and not isinstance(raw_version, bool):
        version = str(raw_version)
    elif isinstance(raw_version, str) and raw_version.strip():
        version = raw_version.strip()[:64]
    else:
        digest_input = json.dumps(
            {"id": profile_id, "defaults": defaults, "enforced": enforced},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        version = hashlib.sha256(digest_input).hexdigest()[:12]

    result: dict[str, Any] = {
        "id": profile_id,
        "name": name,
        "version": version,
        "refresh_interval_seconds": refresh,
        "defaults": defaults,
        "enforced": enforced,
    }
    if provider_str:
        result["provider"] = provider_str
    if metadata:
        result["metadata"] = metadata
    return result


def load_provider_profile(home: Path, *, root_home: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Load and normalize the active provider Configuration Profile, if any."""
    env_path = os.environ.get(PROFILE_ENV_VAR, "").strip()
    if env_path:
        resolved_env = Path(env_path).expanduser()
        raw = _load_yaml_or_json(resolved_env)
        if raw is None:
            logger.warning("conduit_push: %s=%r could not be loaded; failing closed", PROFILE_ENV_VAR, env_path)
            return None
        return _normalize_profile(raw, base_dir=resolved_env.parent)

    profile_dir = Path(home)
    root_dir = Path(root_home) if root_home is not None else _root_home(profile_dir)

    candidates: list[Path] = [profile_dir / name for name in PROFILE_FILENAMES]
    if root_dir != profile_dir:
        candidates.extend(root_dir / name for name in PROFILE_FILENAMES)

    for candidate in candidates:
        if candidate.is_file():
            raw = _load_yaml_or_json(candidate)
            if raw is not None:
                return _normalize_profile(raw, base_dir=candidate.parent)

    raw_cfg = _load_from_root_config(root_dir)
    if raw_cfg is not None:
        return _normalize_profile(raw_cfg, base_dir=root_dir)

    return None


def summarize_profile(profile: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Observability-safe summary of the active profile (no secret values)."""
    if profile is None:
        return None
    summary: dict[str, Any] = {
        "id": profile["id"],
        "name": profile["name"],
        "version": profile["version"],
        "refresh_interval_seconds": profile["refresh_interval_seconds"],
        "defaults_keys": sorted(profile.get("defaults", {}).keys()),
        "enforced_keys": sorted(profile.get("enforced", {}).keys()),
    }
    if profile.get("provider"):
        summary["provider"] = profile["provider"]
    return summary


class ConfigProfileStore:
    """Persists Conduit client configuration profile reports for observability."""

    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.home = Path(home)
        self.path = self.home / CLIENTS_FILE_NAME
        self.clock = clock

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.home.mkdir(parents=True, exist_ok=True)
        lock_path = self.home / f".{CLIENTS_FILE_NAME}.lock"
        with _thread_lock:
            fh = open(lock_path, "a+b")
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                elif msvcrt is not None:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                yield
            finally:
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                finally:
                    fh.close()

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": STORE_VERSION, "clients": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {"version": STORE_VERSION, "clients": {}}
        if not isinstance(data, dict) or not isinstance(data.get("clients"), dict):
            return {"version": STORE_VERSION, "clients": {}}
        return data

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        tmp = self.home / f".{CLIENTS_FILE_NAME}.{os.getpid()}.{threading.get_ident()}.tmp"
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _safe_reported_at(rec: Any) -> float:
        if not isinstance(rec, dict):
            return 0.0
        raw = rec.get("reported_at", 0)
        if isinstance(raw, bool) or raw is None:
            return 0.0
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return val if val == val else 0.0

    def _prune(self, clients: dict[str, Any], now: float) -> dict[str, Any]:
        cutoff = now - CLIENT_TTL_S
        kept = {
            cid: rec
            for cid, rec in clients.items()
            if isinstance(rec, dict) and self._safe_reported_at(rec) >= cutoff
        }
        if len(kept) > MAX_CLIENTS:
            ordered = sorted(kept.items(), key=lambda kv: self._safe_reported_at(kv[1]), reverse=True)
            kept = dict(ordered[:MAX_CLIENTS])
        return kept

    def record_report(
        self,
        body: Any,
        *,
        active_profile: Optional[dict[str, Any]] = None,
        header_platform: Optional[str] = None,
    ) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ConfigProfileError("invalid", "Expected a JSON object")

        installation_id = body.get("installation_id")
        if not isinstance(installation_id, str) or not _INSTALLATION_RE.match(installation_id):
            raise ConfigProfileError("invalid", "installation_id must be an 8-64 character alphanumeric/dash/underscore id")

        raw_platform = body.get("platform") or header_platform or "other"
        platform = raw_platform.strip().lower() if isinstance(raw_platform, str) else "other"
        if platform not in VALID_PLATFORMS:
            platform = "other"

        profile_id = body.get("profile_id")
        if not isinstance(profile_id, str) or not _ID_RE.match(profile_id.strip()):
            raise ConfigProfileError("invalid", "profile_id must be a valid profile identifier")
        profile_id = profile_id.strip()

        profile_version = body.get("profile_version")
        if isinstance(profile_version, (int, float)) and not isinstance(profile_version, bool):
            profile_version = str(profile_version)
        if not isinstance(profile_version, str) or not profile_version.strip() or len(profile_version.strip()) > 64:
            raise ConfigProfileError("invalid", "profile_version must be a non-empty string up to 64 characters")
        profile_version = profile_version.strip()

        raw_status = body.get("status", "applied")
        status = raw_status.strip().lower() if isinstance(raw_status, str) else "applied"
        if status not in VALID_STATUSES:
            raise ConfigProfileError("invalid", f"status must be one of {', '.join(VALID_STATUSES)}")

        app_version = body.get("app_version")
        app_version_str = app_version.strip()[:40] if isinstance(app_version, str) and app_version.strip() else ""

        device_name = body.get("device_name")
        device_name_str = device_name.strip()[:60] if isinstance(device_name, str) and device_name.strip() else ""

        applied_keys = _clean_key_list(body.get("applied_keys"))
        ignored_keys = _clean_key_list(body.get("ignored_keys"))
        discrepancies = _clean_discrepancies(body.get("discrepancies"))

        now = float(self.clock())
        applied_at_raw = body.get("applied_at")
        if isinstance(applied_at_raw, (int, float)) and not isinstance(applied_at_raw, bool) and applied_at_raw > 0:
            applied_at = min(float(applied_at_raw), now + 60.0)
        else:
            applied_at = now

        record: dict[str, Any] = {
            "installation_id": installation_id,
            "platform": platform,
            "profile_id": profile_id,
            "profile_version": profile_version,
            "status": status,
            "applied_keys": applied_keys,
            "ignored_keys": ignored_keys,
            "discrepancies": discrepancies,
            "discrepancy_count": len(discrepancies),
            "applied_at": applied_at,
            "reported_at": now,
        }
        if app_version_str:
            record["app_version"] = app_version_str
        if device_name_str:
            record["device_name"] = device_name_str

        with self._locked():
            data = self._read_unlocked()
            clients = self._prune(data.get("clients", {}), now)
            previous = clients.get(installation_id)
            clients[installation_id] = record
            self._write_unlocked({"version": STORE_VERSION, "clients": clients})

        prev_version = previous.get("profile_version") if isinstance(previous, dict) else None
        if prev_version != profile_version or discrepancies or status == "error":
            logger.info(
                "conduit_push config-profile report: installation=%s platform=%s profile=%s@%s status=%s discrepancies=%d",
                installation_id,
                platform,
                profile_id,
                profile_version,
                status,
                len(discrepancies),
            )

        version_match = (
            active_profile is not None
            and active_profile.get("id") == profile_id
            and active_profile.get("version") == profile_version
        )
        return {
            "recorded_at": now,
            "profile_id": profile_id,
            "profile_version": profile_version,
            "version_match": version_match,
        }

    def status_snapshot(self, active_profile: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        now = float(self.clock())
        with self._locked():
            data = self._read_unlocked()
            clients = self._prune(data.get("clients", {}), now)

        active_id = active_profile.get("id") if active_profile else None
        active_ver = active_profile.get("version") if active_profile else None

        rows: list[dict[str, Any]] = []
        for rec in sorted(clients.values(), key=self._safe_reported_at, reverse=True):
            row = dict(rec)
            row["version_match"] = bool(
                active_profile is not None
                and rec.get("profile_id") == active_id
                and rec.get("profile_version") == active_ver
            )
            rows.append(row)

        return {
            "configured": active_profile is not None,
            "profile": summarize_profile(active_profile),
            "clients": rows,
            "client_count": len(rows),
            "now": now,
        }


def _clean_key_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if len(out) >= MAX_REPORT_KEYS:
            break
        if isinstance(item, str) and _KEY_RE.match(item) and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _clean_discrepancies(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if len(out) >= MAX_DISCREPANCIES:
            break
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not _KEY_RE.match(key):
            continue
        mode = item.get("mode", "default")
        if not isinstance(mode, str) or mode not in VALID_DISCREPANCY_MODES:
            mode = "default"
        action = item.get("action", "detected")
        if not isinstance(action, str) or action not in VALID_DISCREPANCY_ACTIONS:
            action = "detected"
        entry: dict[str, Any] = {
            "key": key,
            "mode": mode,
            "action": action,
            "expected": redact_value(key, _clip_scalar(item.get("expected"))),
            "actual": redact_value(key, _clip_scalar(item.get("actual"))),
        }
        out.append(entry)
    return out


def _clip_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:200]
    if isinstance(value, list):
        return [str(v)[:100] for v in value[:10]]
    return str(value)[:200]

"""Health data from Conduit: the store, its encryption and its queries.

Conduit can share Apple Health data with this profile so Hermes can read it
(off until the user turns it on, per category). The phone sends it straight
to this host over the dashboard connection, never through the push relay.

What arrives:

* buckets: hourly and daily totals or min/avg/max that HealthKit itself
  computes on the phone (it merges iPhone and Watch by the user's source
  priority, which summing raw samples here could not), plus one summary per
  night of sleep. The phone recomputes recent days on every sync and sends
  each metric's window whole, so a window replaces what was stored for it.
* events: things with their own HealthKit id: workouts, sleep stage
  segments, and raw readings when the user turns on detailed readings.
  Deleted ids become tombstones, so a late re-send can't bring them back;
  a tombstone goes after TOMBSTONE_KEPT_S, long past any batch still on its
  way (a new key starts the device over, tombstones with it).

Every ingest body is sealed end to end, on top of whatever TLS the dashboard
has, so a host reached over plain http on a LAN still never carries health
data in the clear. Each device agrees a key with this profile by X25519
(``/health/key``): only public keys cross the wire, so someone who watched
that exchange still can't open later bodies. HKDF-SHA256 and
ChaCha20-Poly1305 (sealing.py, shared with phone, location and the inbox);
the associated data binds a body to its key
and batch.

State lives in the profile's ``conduit-health.sqlite3`` (owner-only). The
dashboard routes (dashboard process) write it and answer sealed voice reads
from it; the ``conduit_health`` tool (agent process) reads it. The dashboard
loads this file and health_tool.py as a private package
(``conduit_push_dashboard_pkg``), so it imports nothing else from the plugin
but sealing.py and profile_sharing.py (standard library only).
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from . import profile_sharing, sealing, sqlite_journal, voice_readers

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-health.sqlite3"
SCHEMA_VERSION = 1
# A device's "Share with this host's other profiles", one meta row each.
OTHER_PROFILES_KEY = "other_profiles:"
# When the phone computed the newest batch a device sent here, beside the
# store like the choice above: store_for orders a device's rows in two
# profiles by it, so a late retry to the profile it left isn't the newer sync.
SENT_KEY = "sent:"
# How far past this host's clock that time is kept (phone_store holds a phone's clock to the same).
# Read only through _sent and _synced_devices, which hold an older row to last_seen as well.
MAX_CLOCK_SKEW_S = 5 * 60
# How long a deleted event's id is kept to turn away a late re-send of it
# (notifier issue 1077). The phone sends only what HealthKit still has, so
# only a batch made before the deletion could carry it again.
TOMBSTONE_KEPT_S = 30 * 86400

SALT = b"conduit-health-v1"
INFO_INGEST = b"conduit-health-v1 ingest device-to-host"
# A live voice call reads the user's own data back (POST /voice-tools/call):
# one key per direction, from the same agreement as ingest.
INFO_VOICE_REQUEST = b"conduit-health-v1 voice device-to-host"
INFO_VOICE_ANSWER = b"conduit-health-v1 voice host-to-device"
AAD_TAG = "conduit-health/1"
NONCE_BYTES = 12
KEY_BYTES = 32

# What Conduit may send, each with its one unit. A metric not listed is
# refused, so the store never fills with names the tool can't explain.
# "sum": cumulative (sum per bucket); "stats": discrete (min/avg/max).
METRICS: dict[str, tuple[str, str, str]] = {
    # metric: (category, unit, aggregation)
    "steps": ("activity", "count", "sum"),
    "distance_walking_running": ("activity", "m", "sum"),
    "distance_cycling": ("activity", "m", "sum"),
    "active_energy": ("activity", "kcal", "sum"),
    "exercise_time": ("activity", "min", "sum"),
    "stand_time": ("activity", "min", "sum"),
    "flights_climbed": ("activity", "count", "sum"),
    "basal_energy": ("activity", "kcal", "sum"),
    "time_in_daylight": ("activity", "min", "sum"),
    "physical_effort": ("activity", "kcal/(hr*kg)", "stats"),
    "heart_rate": ("heart", "count/min", "stats"),
    "resting_heart_rate": ("heart", "count/min", "stats"),
    "walking_heart_rate_average": ("heart", "count/min", "stats"),
    "heart_rate_variability": ("heart", "ms", "stats"),
    "oxygen_saturation": ("vitals", "%", "stats"),
    "respiratory_rate": ("vitals", "count/min", "stats"),
    "blood_pressure_systolic": ("vitals", "mmHg", "stats"),
    "blood_pressure_diastolic": ("vitals", "mmHg", "stats"),
    "wrist_temperature": ("vitals", "degC", "stats"),
    "body_mass": ("body", "kg", "stats"),
    "body_fat_percentage": ("body", "%", "stats"),
    "height": ("body", "m", "stats"),
    "vo2_max": ("fitness", "mL/(kg*min)", "stats"),
    "walking_speed": ("fitness", "m/s", "stats"),
    "six_minute_walk_distance": ("fitness", "m", "stats"),
    "running_speed": ("fitness", "m/s", "stats"),
    "running_stride_length": ("fitness", "m", "stats"),
    "running_ground_contact_time": ("fitness", "ms", "stats"),
    "running_vertical_oscillation": ("fitness", "cm", "stats"),
    "running_power": ("fitness", "W", "stats"),
    "walking_step_length": ("mobility", "m", "stats"),
    "walking_double_support": ("mobility", "%", "stats"),
    "walking_asymmetry": ("mobility", "%", "stats"),
    "stair_ascent_speed": ("mobility", "m/s", "stats"),
    "stair_descent_speed": ("mobility", "m/s", "stats"),
    "walking_steadiness": ("mobility", "%", "stats"),
    "sleep": ("sleep", "min", "night"),
    "workout": ("workouts", "", "event"),
    # One event per logged day of a period, as Apple Health keeps it.
    "menstrual_flow": ("cycle", "", "event"),
    # Plugin 0.213.0+ (hermes-conduit issue 3577): the rest of what Apple
    # Health keeps as numbers. "sum" and "stats" as above.
    "move_time": ("activity", "min", "sum"),
    "distance_swimming": ("activity", "m", "sum"),
    "swimming_strokes": ("activity", "count", "sum"),
    "distance_wheelchair": ("activity", "m", "sum"),
    "push_count": ("activity", "count", "sum"),
    "distance_downhill_snow_sports": ("activity", "m", "sum"),
    "distance_cross_country_skiing": ("activity", "m", "sum"),
    "distance_paddle_sports": ("activity", "m", "sum"),
    "distance_rowing": ("activity", "m", "sum"),
    "distance_skating_sports": ("activity", "m", "sum"),
    "nike_fuel": ("activity", "count", "sum"),
    "heart_rate_recovery": ("heart", "count/min", "stats"),
    "afib_burden": ("heart", "%", "stats"),
    "heart_rate_variability_rmssd": ("heart", "ms", "stats"),
    "body_temperature": ("vitals", "degC", "stats"),
    "sleeping_breathing_disturbances": ("vitals", "count", "stats"),
    "forced_expiratory_volume_1": ("vitals", "L", "stats"),
    "forced_vital_capacity": ("vitals", "L", "stats"),
    "peak_expiratory_flow": ("vitals", "L/min", "stats"),
    "body_mass_index": ("body", "count", "stats"),
    "lean_body_mass": ("body", "kg", "stats"),
    "waist_circumference": ("body", "m", "stats"),
    "cycling_speed": ("fitness", "m/s", "stats"),
    "cycling_power": ("fitness", "W", "stats"),
    "cycling_cadence": ("fitness", "count/min", "stats"),
    "cycling_ftp": ("fitness", "W", "stats"),
    "cross_country_skiing_speed": ("fitness", "m/s", "stats"),
    "paddle_sports_speed": ("fitness", "m/s", "stats"),
    "rowing_speed": ("fitness", "m/s", "stats"),
    "workout_effort": ("fitness", "score", "stats"),
    "estimated_workout_effort": ("fitness", "score", "stats"),
    "basal_body_temperature": ("cycle", "degC", "stats"),
    "environmental_audio_exposure": ("hearing", "dBASPL", "stats"),
    "headphone_audio_exposure": ("hearing", "dBASPL", "stats"),
    "environmental_sound_reduction": ("hearing", "dBASPL", "stats"),
    "blood_glucose": ("other", "mg/dL", "stats"),
    "insulin_delivery": ("other", "IU", "sum"),
    "inhaler_usage": ("other", "count", "sum"),
    "falls": ("other", "count", "sum"),
    "electrodermal_activity": ("other", "uS", "stats"),
    "perfusion_index": ("other", "%", "stats"),
    "blood_alcohol": ("other", "%", "stats"),
    "alcoholic_drinks": ("other", "count", "sum"),
    "uv_exposure": ("other", "count", "stats"),
    "underwater_depth": ("other", "m", "stats"),
    "water_temperature": ("other", "degC", "stats"),
    "dietary_energy": ("nutrition", "kcal", "sum"),
    "dietary_water": ("nutrition", "mL", "sum"),
    "dietary_caffeine": ("nutrition", "mg", "sum"),
    "dietary_protein": ("nutrition", "g", "sum"),
    "dietary_carbohydrates": ("nutrition", "g", "sum"),
    "dietary_sugar": ("nutrition", "g", "sum"),
    "dietary_fiber": ("nutrition", "g", "sum"),
    "dietary_fat": ("nutrition", "g", "sum"),
    "dietary_fat_saturated": ("nutrition", "g", "sum"),
    "dietary_fat_monounsaturated": ("nutrition", "g", "sum"),
    "dietary_fat_polyunsaturated": ("nutrition", "g", "sum"),
    "dietary_cholesterol": ("nutrition", "mg", "sum"),
    "dietary_sodium": ("nutrition", "mg", "sum"),
    "dietary_potassium": ("nutrition", "mg", "sum"),
    "dietary_chloride": ("nutrition", "mg", "sum"),
    "dietary_calcium": ("nutrition", "mg", "sum"),
    "dietary_iron": ("nutrition", "mg", "sum"),
    "dietary_magnesium": ("nutrition", "mg", "sum"),
    "dietary_phosphorus": ("nutrition", "mg", "sum"),
    "dietary_zinc": ("nutrition", "mg", "sum"),
    "dietary_copper": ("nutrition", "mg", "sum"),
    "dietary_manganese": ("nutrition", "mg", "sum"),
    "dietary_selenium": ("nutrition", "mcg", "sum"),
    "dietary_iodine": ("nutrition", "mcg", "sum"),
    "dietary_chromium": ("nutrition", "mcg", "sum"),
    "dietary_molybdenum": ("nutrition", "mcg", "sum"),
    "dietary_vitamin_a": ("nutrition", "mcg", "sum"),
    "dietary_vitamin_b6": ("nutrition", "mg", "sum"),
    "dietary_vitamin_b12": ("nutrition", "mcg", "sum"),
    "dietary_vitamin_c": ("nutrition", "mg", "sum"),
    "dietary_vitamin_d": ("nutrition", "mcg", "sum"),
    "dietary_vitamin_e": ("nutrition", "mg", "sum"),
    "dietary_vitamin_k": ("nutrition", "mcg", "sum"),
    "dietary_thiamin": ("nutrition", "mg", "sum"),
    "dietary_riboflavin": ("nutrition", "mg", "sum"),
    "dietary_niacin": ("nutrition", "mg", "sum"),
    "dietary_folate": ("nutrition", "mcg", "sum"),
    "dietary_biotin": ("nutrition", "mcg", "sum"),
    "dietary_pantothenic_acid": ("nutrition", "mg", "sum"),
}
# What Apple Health keeps as logged entries rather than numbers (a symptom,
# a test result, a notification the Watch gave, a stand hour): one "record"
# event each, its metric the entry's type, with `data.value` one of its
# type's values (none for a type that has only the entry itself). Each is
# in METRICS too, so /health/status lists it and Conduit sends only these.
# name: (category, values)
RECORD_VALUES: dict[str, tuple[str, ...]] = {
    "none": (),
    "severity": ("unspecified", "not_present", "mild", "moderate", "severe"),
    "appetite": ("unspecified", "no_change", "decreased", "increased"),
    "presence": ("present", "not_present"),
    "bleeding": ("unspecified", "none", "light", "medium", "heavy"),
    "cervical_mucus": ("dry", "sticky", "creamy", "watery", "egg_white"),
    "contraceptive": ("unspecified", "implant", "injection", "intrauterine_device", "intravaginal_ring", "oral",
                      "patch"),
    "menopausal": ("none", "perimenopause", "menopause"),
    "ovulation": ("negative", "lh_surge", "estrogen_surge", "indeterminate"),
    "pregnancy_test": ("negative", "positive", "indeterminate"),
    "progesterone_test": ("negative", "positive", "indeterminate"),
    "stand_hour": ("stood", "idle"),
    "low_cardio": ("low_fitness",),
    "steadiness": ("initial_low", "initial_very_low", "repeat_low", "repeat_very_low"),
    "environmental_audio": ("momentary_limit",),
    "headphone_audio": ("seven_day_limit",),
}
RECORDS: dict[str, tuple[str, str]] = {
    "abdominal_cramps": ("symptoms", "severity"),
    "bloating": ("symptoms", "severity"),
    "constipation": ("symptoms", "severity"),
    "diarrhea": ("symptoms", "severity"),
    "heartburn": ("symptoms", "severity"),
    "nausea": ("symptoms", "severity"),
    "vomiting": ("symptoms", "severity"),
    "appetite_changes": ("symptoms", "appetite"),
    "chills": ("symptoms", "severity"),
    "dizziness": ("symptoms", "severity"),
    "fainting": ("symptoms", "severity"),
    "fatigue": ("symptoms", "severity"),
    "fever": ("symptoms", "severity"),
    "generalized_body_ache": ("symptoms", "severity"),
    "hot_flashes": ("symptoms", "severity"),
    "chest_tightness_or_pain": ("symptoms", "severity"),
    "coughing": ("symptoms", "severity"),
    "rapid_pounding_or_fluttering_heartbeat": ("symptoms", "severity"),
    "shortness_of_breath": ("symptoms", "severity"),
    "skipped_heartbeat": ("symptoms", "severity"),
    "wheezing": ("symptoms", "severity"),
    "lower_back_pain": ("symptoms", "severity"),
    "headache": ("symptoms", "severity"),
    "memory_lapse": ("symptoms", "severity"),
    "mood_changes": ("symptoms", "presence"),
    "loss_of_smell": ("symptoms", "severity"),
    "loss_of_taste": ("symptoms", "severity"),
    "runny_nose": ("symptoms", "severity"),
    "sore_throat": ("symptoms", "severity"),
    "sinus_congestion": ("symptoms", "severity"),
    "breast_pain": ("symptoms", "severity"),
    "pelvic_pain": ("symptoms", "severity"),
    "vaginal_dryness": ("symptoms", "severity"),
    "acne": ("symptoms", "severity"),
    "dry_skin": ("symptoms", "severity"),
    "hair_loss": ("symptoms", "severity"),
    "night_sweats": ("symptoms", "severity"),
    "sleep_changes": ("symptoms", "presence"),
    "bladder_incontinence": ("symptoms", "severity"),
    "bleeding_after_menopause": ("cycle", "bleeding"),
    "bleeding_after_pregnancy": ("cycle", "bleeding"),
    "bleeding_during_pregnancy": ("cycle", "bleeding"),
    "cervical_mucus_quality": ("cycle", "cervical_mucus"),
    "contraceptive": ("cycle", "contraceptive"),
    "infrequent_menstrual_cycles": ("cycle", "none"),
    "intermenstrual_bleeding": ("cycle", "none"),
    "irregular_menstrual_cycles": ("cycle", "none"),
    "lactation": ("cycle", "none"),
    "menopausal_state": ("cycle", "menopausal"),
    "ovulation_test_result": ("cycle", "ovulation"),
    "persistent_intermenstrual_bleeding": ("cycle", "none"),
    "pregnancy": ("cycle", "none"),
    "pregnancy_test_result": ("cycle", "pregnancy_test"),
    "progesterone_test_result": ("cycle", "progesterone_test"),
    "prolonged_menstrual_periods": ("cycle", "none"),
    "sexual_activity": ("cycle", "none"),
    "stand_hour": ("activity", "stand_hour"),
    "low_cardio_fitness_event": ("fitness", "low_cardio"),
    "walking_steadiness_event": ("mobility", "steadiness"),
    "high_heart_rate_event": ("heart", "none"),
    "low_heart_rate_event": ("heart", "none"),
    "irregular_heart_rhythm_event": ("heart", "none"),
    "hypertension_event": ("vitals", "none"),
    "sleep_apnea_event": ("vitals", "none"),
    "environmental_audio_exposure_event": ("hearing", "environmental_audio"),
    "headphone_audio_exposure_event": ("hearing", "headphone_audio"),
    "mindful_session": ("other", "none"),
    "handwashing_event": ("other", "none"),
    "toothbrushing_event": ("other", "none"),
}
# What a record may carry beside its value: whether protection was used
# (1 or 0), the heart rate a high or low heart rate notification was set to
# (count/min), and the sound level a loud-noise notification heard (dBASPL).
RECORD_EXTRAS: dict[str, tuple[str, ...]] = {
    "sexual_activity": ("protection_used",),
    "high_heart_rate_event": ("threshold",),
    "low_heart_rate_event": ("threshold",),
    "environmental_audio_exposure_event": ("level",),
    "headphone_audio_exposure_event": ("level",),
}
METRICS.update({name: (category, "", "record") for name, (category, _) in RECORDS.items()})
SYMPTOMS = tuple(name for name, (category, _) in RECORDS.items() if category == "symptoms")
CATEGORIES = ("activity", "heart", "sleep", "workouts", "body", "vitals", "fitness", "mobility", "cycle", "symptoms",
              "hearing", "nutrition", "other")
GRAINS = ("hour", "day", "night")
EVENT_KINDS = ("workout", "sleep", "sample", "cycle", "record")
# A record can last much longer than a workout (a pregnancy, a contraceptive,
# lactation): up to this many days.
MAX_RECORD_DAYS = 3660
# How heavy a logged day of a period was; "unspecified" is a day logged
# without a level, "none" one logged as no flow.
FLOWS = ("unspecified", "none", "light", "medium", "heavy")
SLEEP_STAGES = ("in_bed", "asleep", "core", "deep", "rem", "awake")
NIGHT_FIELDS = ("asleep", "in_bed", "core", "deep", "rem", "awake", "unspecified")

MAX_DEVICES = 4
MAX_ITEMS = 6000  # buckets + events + deletions in one batch
MAX_WINDOWS = 200
MAX_EVENT_DATA_KEYS = 16
MAX_TEXT_CHARS = 120
MAX_DEVICE_NAME_CHARS = 60
# A window may cover at most this much (backfill sends a year of daily
# buckets for a metric in one window).
MAX_WINDOW_DAYS = 400
EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)

_DEVICE_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_EVENT_ID = re.compile(r"^[A-Za-z0-9:_-]{1,80}\Z")
_BATCH_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_KID = re.compile(r"^[0-9a-f]{32}\Z")
# A voice tool's name, bound into the sealed request and answer.
_VOICE_TOOL = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
_TZ = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}\Z")

# Line breaks, other control characters and invisible format characters
# (bidi overrides, zero-width), which could make a device name or source
# read like instructions in the agent's tool result.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]+")

_thread_lock = threading.Lock()


@contextlib.contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as calls_store: flock where there is one, a
    # first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):  # about a minute
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield


class HealthError(ValueError):
    """A request this store won't take; ``code`` is a short machine word and
    ``status`` the HTTP status the route answers with."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


# --- Encoding and crypto -----------------------------------------------------


def b64u(value: bytes) -> str:
    return sealing.b64u(value)


def unb64u(value: Any) -> bytes:
    return sealing.unb64u(value, HealthError)


def crypto_available() -> bool:
    return sealing.crypto_available()


def key_id(device_public: bytes, host_public: bytes) -> str:
    return sealing.key_id(b"conduit-health-kid\n", device_public, host_public)


def derive_key(shared: bytes, device_id: str, device_public: bytes, host_public: bytes,
               purpose: bytes = INFO_INGEST) -> bytes:
    return sealing.derive_key(shared, SALT, purpose, device_id, device_public, host_public)


def agree(host_private: bytes, device_public: bytes) -> bytes:
    return sealing.agree(host_private, device_public, HealthError)


def new_host_keypair() -> tuple[bytes, bytes]:
    return sealing.new_host_keypair()


def ingest_aad(kid: str, device_id: str, batch_id: str) -> bytes:
    return "\n".join([AAD_TAG, "ingest", f"kid={kid}", f"dev={device_id}", f"batch={batch_id}"]).encode("utf-8")


def voice_aad(direction: str, tool: str, kid: str, device_id: str, call_id: str) -> bytes:
    """``direction`` is "request" or "answer"; ``tool`` is the voice tool asked."""
    return "\n".join([AAD_TAG, f"voice-{direction}", f"tool={tool}", f"kid={kid}", f"dev={device_id}",
                      f"call={call_id}"]).encode("utf-8")


def seal(key: bytes, plaintext: bytes, aad: bytes, nonce: bytes | None = None) -> tuple[str, str]:
    """The phone's side, here for tests and the CLI's self-check."""
    return sealing.seal(key, plaintext, aad, nonce)


def open_sealed(key: bytes, nonce: str, ciphertext: str, aad: bytes) -> bytes:
    return sealing.open_sealed(key, nonce, ciphertext, aad, HealthError, 'set up health sync again')


# --- Time helpers --------------------------------------------------------------


def _parse_time(value: Any, field: str, ahead_days: int = 2) -> datetime:
    """An ISO 8601 time with an offset (the phone's local offset is kept so
    "the 13th" means the user's 13th), at most ``ahead_days`` from now."""
    if not isinstance(value, str) or len(value) > 40:
        raise HealthError("malformed", f"{field} must be an ISO 8601 time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HealthError("malformed", f"{field} must be an ISO 8601 time") from None
    if parsed.tzinfo is None:
        raise HealthError("malformed", f"{field} needs a UTC offset")
    if parsed < EARLIEST or parsed > datetime.now(timezone.utc) + timedelta(days=ahead_days):
        raise HealthError("malformed", f"{field} is out of range")
    return parsed


def _epoch(value: datetime) -> int:
    return int(value.timestamp())


def _iso_utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _number(value: Any, field: str, *, allow_none: bool = True) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise HealthError("malformed", f"{field} must be a finite number")
    if abs(value) > 1e9:
        raise HealthError("malformed", f"{field} is out of range")
    return float(value)


def _text(value: Any, field: str, limit: int = MAX_TEXT_CHARS) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise HealthError("malformed", f"{field} must be text of at most {limit} characters")
    return _CONTROL.sub(" ", value).strip() or None


def _flat_data(value: Any, field: str) -> dict[str, Any]:
    """A small flat object of numbers and short text, nothing nested."""
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_EVENT_DATA_KEYS:
        raise HealthError("malformed", f"{field} must be an object with at most {MAX_EVENT_DATA_KEYS} keys")
    clean: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key):
            raise HealthError("malformed", f"{field} keys must be short snake_case names")
        if isinstance(item, str):
            text = _text(item, f"{field}.{key}")
            if text is not None:
                clean[key] = text
        elif item is None:
            continue
        else:
            clean[key] = _number(item, f"{field}.{key}", allow_none=False)
    return clean


# --- Store -----------------------------------------------------------------------


class HealthStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time, *, owner: str | None = None) -> None:
        """``owner``: the profile this store belongs to, when another profile
        reads it through "Share with this host's other profiles"
        (store_for); its reads then see only the devices that turned that
        on."""
        self.path = Path(home) / FILE_NAME
        self.clock = clock
        self.owner = owner

    # Connections ---------------------------------------------------------------

    def exists(self) -> bool:
        return self.path.exists()

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """The writers' lock: a lock file beside the database, which every
        process (two dashboards, the agent) and thread takes through its own
        handle, then this process's thread lock. The file lock comes first,
        so waiting on another process never holds up other profiles' stores
        here. The lock file outlives a wipe, so a writer waiting on it never
        races the unlink."""
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(lock_path, flags, 0o600), "a+b") as handle, _exclusive(handle), _thread_lock:
            yield

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._locked():
            if not self.path.exists():
                # Owner-only from the first byte; SQLite gives the -wal and
                # -shm files the same mode.
                os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
            os.chmod(self.path, 0o600)
            connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            try:
                sqlite_journal.apply(connection, self.path)
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    _migrate(connection, self.clock())
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                connection.close()

    @contextlib.contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        if not self.path.exists():
            yield None
            return
        try:
            connection = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=15)
        except sqlite3.DatabaseError:
            # Deleted since the check above (a wipe).
            yield None
            return
        try:
            # Only opening counts as "unreadable"; an error in the caller's
            # own query goes up as it is.
            try:
                connection.execute("PRAGMA query_only=ON")
                readable = _meta(connection, "schema") == str(SCHEMA_VERSION)
            except sqlite3.DatabaseError:
                readable = False
            yield connection if readable else None
        finally:
            connection.close()

    # Keys ------------------------------------------------------------------------

    def register_key(self, body: Any) -> dict[str, Any]:
        """A device's X25519 public key in, this profile's for that device
        out. Replaces the device's earlier key (the phone re-keys after a
        reinstall or when the user turns sync off and on). A new device key
        drops what the earlier key sent, which the phone then sends again;
        the same device key again keeps it and only refreshes the host key."""
        if not isinstance(body, dict):
            raise HealthError("malformed", "Expected a JSON object")
        device_id = body.get("device_id")
        if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
            raise HealthError("malformed", "device_id must be 8-64 letters, digits, - or _")
        name = _text(body.get("device_name"), "device_name", MAX_DEVICE_NAME_CHARS) or "iPhone"
        device_public = unb64u(body.get("public_key"))
        if len(device_public) != 32:
            raise HealthError("malformed", "public_key must be a 32-byte X25519 key")
        if not crypto_available():
            raise HealthError("no_crypto", "Health sync needs the cryptography package on this host", status=501)
        host_private, host_public = new_host_keypair()
        agree(host_private, device_public)  # refuses a low-order key now, not at the first ingest
        kid = key_id(device_public, host_public)
        now = int(self.clock())
        with self._write() as db:
            known = db.execute("SELECT device_public FROM devices WHERE id=?", (device_id,)).fetchone()
            count = db.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
            if not known and count >= MAX_DEVICES:
                raise HealthError("too_many_devices",
                                  f"This profile already keeps health data from {MAX_DEVICES} devices; delete one "
                                  "from Conduit first", status=409)
            if known and bytes(known[0]) != device_public:
                # A new device key starts the device over: what the old key
                # sent can't be read back with the new one (a voice read), and
                # the phone re-sends everything after a new key anyway. The
                # same device key again keeps the data: only that device's
                # private key can use what this exchange agrees.
                for table in ("buckets", "events", "tombstones", "windows"):
                    db.execute(f"DELETE FROM {table} WHERE device=?", (device_id,))
                db.execute("DELETE FROM meta WHERE key=?", (_readers_key(device_id),))
                db.execute("DELETE FROM meta WHERE key=?", (OTHER_PROFILES_KEY + device_id,))
                db.execute("DELETE FROM meta WHERE key=?", (SENT_KEY + device_id,))
            db.execute(
                "INSERT INTO devices(id, name, device_public, host_private, host_public, kid, created_at, last_seen)"
                " VALUES(?,?,?,?,?,?,?,NULL)"
                " ON CONFLICT(id) DO UPDATE SET name=excluded.name, device_public=excluded.device_public,"
                " host_private=excluded.host_private, host_public=excluded.host_public, kid=excluded.kid,"
                " created_at=excluded.created_at,"
                " last_seen=CASE WHEN devices.device_public=excluded.device_public THEN devices.last_seen END,"
                " tz=CASE WHEN devices.device_public=excluded.device_public THEN devices.tz END,"
                " categories=CASE WHEN devices.device_public=excluded.device_public THEN devices.categories END,"
                " detailed=CASE WHEN devices.device_public=excluded.device_public THEN devices.detailed END",
                (device_id, name, device_public, host_private, host_public, kid, now),
            )
            generation = _meta(db, "generation")
        return {"kid": kid, "host_public_key": b64u(host_public), "generation": generation}

    def _still_keyed(self, device_id: str, kid: str) -> None:
        """Refuses once the device has registered again since ``kid`` was
        checked. A sealed answer's read runs in its own connection after the
        request is opened, so a re-registration (and the new key's upload) can
        land in between; checking again after the read means an answer is
        sealed to ``kid`` only if no newer key's data could have been read.
        Every registration mints a new host key, so a kid never comes back."""
        with self._read() as db:
            row = None if db is None else db.execute("SELECT kid FROM devices WHERE id=?", (device_id,)).fetchone()
        if row is None or row[0] != kid:
            raise HealthError("unknown_key", "This device's health key isn't on this profile; set it up again",
                              status=409)

    def _device_key(self, db: sqlite3.Connection, device_id: str, kid: str, purpose: bytes = INFO_INGEST) -> bytes:
        row = db.execute("SELECT device_public, host_private, host_public, kid FROM devices WHERE id=?",
                         (device_id,)).fetchone()
        if row is None or row[3] != kid:
            raise HealthError("unknown_key", "This device's health key isn't on this profile; set it up again",
                              status=409)
        device_public, host_private, host_public = bytes(row[0]), bytes(row[1]), bytes(row[2])
        return derive_key(agree(host_private, device_public), device_id, device_public, host_public, purpose)

    # Voice reads ---------------------------------------------------------------------

    def open_voice_request(self, envelope: Any) -> tuple[str, dict[str, Any], Callable[[Any], dict[str, str]]]:
        """A live voice call's sealed read from one device: its device id, the
        opened request, and a function that seals the answer for that device
        alone. Only a device holding its own key can ask, and the caller reads
        only that device's data (``reader(device_id, exact=True)``)."""
        if not isinstance(envelope, dict) or type(envelope.get("v")) is not int or envelope.get("v") != 1:
            raise HealthError("malformed", "Expected a version 1 sealed request")
        device_id, kid, call_id = envelope.get("device_id"), envelope.get("kid"), envelope.get("call_id")
        tool = envelope.get("tool")
        if not isinstance(tool, str) or not _VOICE_TOOL.match(tool):
            raise HealthError("malformed", "tool is malformed")
        if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
            raise HealthError("malformed", "device_id is malformed")
        if not isinstance(kid, str) or not _KID.match(kid):
            raise HealthError("malformed", "kid is malformed")
        if not isinstance(call_id, str) or not _BATCH_ID.match(call_id):
            raise HealthError("malformed", "call_id is malformed")
        if not crypto_available():
            raise HealthError("no_crypto", "Health sync needs the cryptography package on this host", status=501)
        with self._read() as db:
            if db is None:
                raise HealthError("unknown_key", "This device's health key isn't on this profile; set it up again",
                                  status=409)
            request_key = self._device_key(db, device_id, kid, INFO_VOICE_REQUEST)
            answer_key = self._device_key(db, device_id, kid, INFO_VOICE_ANSWER)
        plaintext = open_sealed(request_key, envelope.get("nonce"), envelope.get("ct"),
                                voice_aad("request", tool, kid, device_id, call_id))
        try:
            request = json.loads(plaintext)
        except (ValueError, RecursionError):
            raise HealthError("malformed", "The sealed request isn't JSON") from None
        if not isinstance(request, dict) or request.get("call_id") != call_id:
            raise HealthError("malformed", "The sealed request doesn't match its envelope")

        def seal_answer(answer: Any) -> dict[str, str]:
            self._still_keyed(device_id, kid)
            body = json.dumps({"call_id": call_id, "result": answer}, ensure_ascii=False).encode("utf-8")
            nonce, ct = seal(answer_key, body, voice_aad("answer", tool, kid, device_id, call_id))
            return {"nonce": nonce, "ct": ct}

        return device_id, request, seal_answer

    # Ingest --------------------------------------------------------------------

    def ingest(self, envelope: Any) -> dict[str, Any]:
        if not isinstance(envelope, dict) or type(envelope.get("v")) is not int or envelope.get("v") != 1:
            raise HealthError("malformed", "Expected a version 1 sealed batch")
        device_id, kid, batch_id = envelope.get("device_id"), envelope.get("kid"), envelope.get("batch_id")
        if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
            raise HealthError("malformed", "device_id is malformed")
        if not isinstance(kid, str) or not _KID.match(kid):
            raise HealthError("malformed", "kid is malformed")
        if not isinstance(batch_id, str) or not _BATCH_ID.match(batch_id):
            raise HealthError("malformed", "batch_id is malformed")
        if not crypto_available():
            raise HealthError("no_crypto", "Health sync needs the cryptography package on this host", status=501)
        now = int(self.clock())
        with self._write() as db:
            key = self._device_key(db, device_id, kid)
            plaintext = open_sealed(key, envelope.get("nonce"), envelope.get("ct"), ingest_aad(kid, device_id, batch_id))
            try:
                batch = json.loads(plaintext)
            except (ValueError, RecursionError):
                raise HealthError("malformed", "The sealed batch isn't JSON") from None
            if not isinstance(batch, dict) or batch.get("batch_id") != batch_id:
                raise HealthError("malformed", "The sealed batch doesn't match its envelope")
            result = _apply(db, device_id, batch, now)
            generation = _meta(db, "generation")
        return {**result, "generation": generation}

    # Status and wipe ---------------------------------------------------------------

    def status(self, device_id: Any = None) -> dict[str, Any]:
        with self._read() as db:
            # Every metric this plugin keeps, so the phone sends only those: a
            # window of one it doesn't know refuses the whole batch, and an
            # older plugin, which leaves this out, knows only its own.
            if db is None:
                return {"stored": False, "generation": None, "device": None, "metrics": sorted(METRICS)}
            answer: dict[str, Any] = {"stored": True, "generation": _meta(db, "generation"), "device": None,
                                      "metrics": sorted(METRICS)}
            if isinstance(device_id, str) and _DEVICE_ID.match(device_id):
                row = db.execute("SELECT kid, last_seen, categories FROM devices WHERE id=?", (device_id,)).fetchone()
                if row is not None:
                    # No row counts: the phone asks on every pass, and counting the device's whole
                    # history there grew with every day it kept (notifier issue 1077).
                    answer["device"] = {"kid": row[0], "last_sync": _iso_utc(row[1]) if row[1] else None,
                                        "categories": json.loads(row[2] or "[]")}
            return answer

    def wipe(self, device_id: Any = None) -> dict[str, Any]:
        """Deletes one device's health data and key, or everything when
        ``device_id`` is None. The file goes once no device is left."""
        if device_id is not None and (not isinstance(device_id, str) or not _DEVICE_ID.match(device_id)):
            raise HealthError("malformed", "device_id is malformed")
        if not self.path.exists():
            return {"deleted": True, "remaining_devices": 0}
        with self._write() as db:
            for table in ("buckets", "events", "tombstones", "windows", "devices"):
                column = "id" if table == "devices" else "device"
                if device_id is None:
                    db.execute(f"DELETE FROM {table}")
                else:
                    db.execute(f"DELETE FROM {table} WHERE {column}=?", (device_id,))
            if device_id is None:
                db.execute("DELETE FROM meta WHERE key LIKE 'voice_readers:%'")
                db.execute("DELETE FROM meta WHERE key LIKE ?", (OTHER_PROFILES_KEY + "%",))
                db.execute("DELETE FROM meta WHERE key LIKE ?", (SENT_KEY + "%",))
            else:
                db.execute("DELETE FROM meta WHERE key=?", (_readers_key(device_id),))
                db.execute("DELETE FROM meta WHERE key=?", (OTHER_PROFILES_KEY + device_id,))
                db.execute("DELETE FROM meta WHERE key=?", (SENT_KEY + device_id,))
        # The file goes once no device is left. Counted again under the
        # writers' lock, so a key registered since the delete stays.
        with self._locked():
            remaining = self._device_count()
            if remaining == 0:
                # Companions first: a crash part-way never leaves a WAL that a
                # fresh database could pick up.
                for suffix in ("-wal", "-shm", "-journal", ""):
                    # Windows refuses while a reader has it open; the data
                    # is already deleted, and the next wipe tries again.
                    with contextlib.suppress(OSError):
                        os.unlink(f"{self.path}{suffix}")
        return {"deleted": True, "remaining_devices": remaining}

    def _device_count(self) -> int:
        """Devices in the store; the caller holds ``_locked()``."""
        if not self.path.exists():
            return 0
        connection = sqlite3.connect(self.path, timeout=15)
        try:
            return connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        except sqlite3.DatabaseError:
            return 0
        finally:
            connection.close()

    # Queries (the agent's tool) ------------------------------------------------------

    def voice_reader_device(self, reader: str) -> str | None:
        """The device whose user lets ``reader`` read its health on a
        signed-in call, the one that synced last; None when none does."""
        with self._read() as db:
            if db is None:
                return None
            for device_id, readers in db.execute(
                    "SELECT devices.id, meta.value FROM devices JOIN meta ON meta.key = 'voice_readers:' || devices.id"
                    " ORDER BY devices.last_seen IS NULL, devices.last_seen DESC"):
                try:
                    allowed = json.loads(readers)
                except ValueError:
                    continue
                if isinstance(allowed, dict):
                    allowed = allowed.get("readers")
                # Another profile's store offers only the devices that share out.
                if self.owner is not None and not shares_out(db, device_id):
                    continue
                if isinstance(allowed, list) and reader in allowed:
                    return device_id
            return None

    def has_synced_device(self) -> bool:
        """Whether ``overview()`` would list a device: one that has synced,
        and for another profile's store one that shares out. Reads the
        devices table (and meta, for another profile's store), never the
        readings, so it stays instant however much
        history the store holds (the tool's availability check runs it on
        every agent build, and Hermes gives that check 10 s)."""
        with self._read() as db:
            if db is None:
                return False
            for (device_id,) in db.execute("SELECT id FROM devices WHERE last_seen IS NOT NULL"):
                if self.owner is None or shares_out(db, device_id):
                    return True
            return False

    def overview(self, only: str | None = None) -> dict[str, Any]:
        """``only``: one device id (a voice read); no other device is read."""
        with self._read() as db:
            if db is None:
                return {"devices": []}
            devices = []
            for device_id, name, last_seen, categories, tz, detailed in db.execute(
                    "SELECT id, name, last_seen, categories, tz, detailed FROM devices"
                    " WHERE last_seen IS NOT NULL AND (? IS NULL OR id=?) ORDER BY last_seen DESC",
                    (only, only)).fetchall():
                if self.owner is not None and not shares_out(db, device_id):
                    continue
                metrics = {}
                for metric, grain, first, last in db.execute(
                        "SELECT metric, grain, MIN(date), MAX(date) FROM buckets WHERE device=?"
                        " GROUP BY metric, grain", (device_id,)):
                    entry = metrics.setdefault(metric, {"unit": METRICS.get(metric, ("", "", ""))[1], "grains": []})
                    entry["grains"].append(grain)
                    entry["first"] = min(entry.get("first", first), first)
                    entry["last"] = max(entry.get("last", last), last)
                for metric, kind, count, first, last in db.execute(
                        "SELECT metric, kind, COUNT(*), MIN(start_local),"
                        " MAX(MAX(start_local, COALESCE(end_local, start_local))) FROM events WHERE device=?"
                        " GROUP BY metric, kind", (device_id,)):
                    entry = metrics.setdefault(metric, {"unit": METRICS.get(metric, ("", "", ""))[1], "grains": []})
                    entry.setdefault("events", {})[kind] = count
                    entry["first"] = min(entry.get("first", first[:10]), first[:10])
                    entry["last"] = max(entry.get("last", last[:10]), last[:10])
                devices.append({"id": device_id, "name": name, "last_sync": _iso_utc(last_seen),
                                "time_zone": tz, "categories": json.loads(categories or "[]"),
                                "detailed_readings": json.loads(detailed or "[]"), "metrics": metrics})
            return {"devices": devices}

    def latest_device(self, db: sqlite3.Connection, wanted: Any = None,
                      exact: bool = False) -> tuple[str, str, int] | None:
        """``exact``: ``wanted`` is a device id, matched only as an id (a voice
        read, where another device's name must never stand in for it)."""
        rows = db.execute("SELECT id, name, last_seen FROM devices WHERE last_seen IS NOT NULL"
                          " ORDER BY last_seen DESC").fetchall()
        if self.owner is not None:
            rows = [row for row in rows if shares_out(db, row[0])]
        if exact:
            rows = [row for row in rows if row[0] == wanted]
            return (rows[0][0], rows[0][1], rows[0][2]) if rows else None
        if isinstance(wanted, str) and wanted:
            rows = [row for row in rows if row[0] == wanted] or [
                row for row in rows if row[1].casefold() == wanted.casefold()]
            if len(rows) != 1:
                raise HealthError("unknown_device", "No single device has that id or name; use one from overview")
        return (rows[0][0], rows[0][1], rows[0][2]) if rows else None

    @contextlib.contextmanager
    def reader(self, device: Any = None,
               exact: bool = False) -> Iterator[tuple[sqlite3.Connection, tuple[str, str, int]] | None]:
        with self._read() as db:
            if db is None:
                yield None
                return
            chosen = self.latest_device(db, device, exact)
            yield (db, chosen) if chosen else None

    def daily(self, db: sqlite3.Connection, device: str, metrics: list[str], start: str, end: str) -> list[dict]:
        rows: dict[str, dict[str, Any]] = {}
        placeholders = ",".join("?" * len(metrics))
        for metric, day, total, low, mean, high, count in db.execute(
                f"SELECT metric, date, sum, min, avg, max, count FROM buckets WHERE device=? AND grain='day'"
                f" AND metric IN ({placeholders}) AND date BETWEEN ? AND ? ORDER BY date",
                (device, *metrics, start, end)):
            rows.setdefault(day, {"date": day})[metric] = _value(metric, total, low, mean, high, count)
        return [rows[day] for day in sorted(rows)]

    def hourly(self, db: sqlite3.Connection, device: str, metrics: list[str], day: str) -> list[dict]:
        rows: dict[str, dict[str, Any]] = {}
        placeholders = ",".join("?" * len(metrics))
        for metric, start, total, low, mean, high, count in db.execute(
                f"SELECT metric, start_local, sum, min, avg, max, count FROM buckets WHERE device=?"
                f" AND grain='hour' AND metric IN ({placeholders}) AND date=? ORDER BY start_utc",
                (device, *metrics, day)):
            hour = start[11:16]
            rows.setdefault(hour, {"hour": hour})[metric] = _value(metric, total, low, mean, high, count)
        return [rows[hour] for hour in sorted(rows)]

    def nights(self, db: sqlite3.Connection, device: str, start: str, end: str) -> list[dict]:
        answer = []
        for day, data, source in db.execute(
                "SELECT date, data, source FROM buckets WHERE device=? AND grain='night' AND metric='sleep'"
                " AND date BETWEEN ? AND ? ORDER BY date", (device, start, end)):
            night = {"night_ending": day, **json.loads(data or "{}")}
            if source:
                night["source"] = source
            answer.append(night)
        return answer

    def events(self, db: sqlite3.Connection, device: str, kind: str, metric: str | None, start: str, end: str,
               limit: int, activity: str | None = None, *, sample_window: tuple[int, int] | None = None,
               sample_offset: int = 0) -> tuple[list[dict], bool]:
        query = ("SELECT metric, start_local, end_local, value, unit, data, source FROM events"
                 " WHERE device=? AND kind=? AND substr(start_local,1,10) BETWEEN ? AND ?")
        args: list[Any] = [device, kind, start, end]
        if metric:
            query += " AND metric=?"
            args.append(metric)
        if activity:
            # Filtered before the limit, so a busy range still finds them.
            query += " AND lower(json_extract(data, '$.activity'))=?"
            args.append(activity.lower())
        if kind == "sample":
            if sample_window is not None:
                query += " AND start_utc>=? AND start_utc<?"
                args.extend(sample_window)
            # SQLite offsets are signed 64-bit. Larger offsets are past any result set.
            if sample_offset >= 2**63:
                return [], False
            query += " ORDER BY start_utc, id LIMIT ? OFFSET ?"
            args.extend((limit + 1, sample_offset))
        else:
            query += " ORDER BY start_utc LIMIT ?"
            args.append(limit + 1)
        found = []
        for event_metric, start_local, end_local, value, unit, data, source in db.execute(query, args):
            entry: dict[str, Any] = {"start": start_local, "end": end_local}
            if kind == "sample":
                entry["metric"] = event_metric
            if value is not None:
                entry["value"] = _round(value)
                entry["unit"] = unit
            # A workout's own details, never in place of the fixed fields.
            for key, item in json.loads(data or "{}").items():
                if key not in _EVENT_FIELDS:
                    entry[key] = item
            if source:
                entry["source"] = source
            found.append(entry)
        return found[:limit], len(found) > limit

    def records(self, db: sqlite3.Connection, device: str, types: list[str], start: str, end: str,
                limit: int) -> tuple[list[dict], bool]:
        """Logged entries of ``types`` that overlap the local dates
        [start, end]: a pregnancy that began before the range still shows."""
        if not types:
            return [], False
        placeholders = ",".join("?" * len(types))
        found = []
        for metric, start_local, end_local, data, source in db.execute(
                f"SELECT metric, start_local, end_local, data, source FROM events WHERE device=? AND kind='record'"
                f" AND metric IN ({placeholders}) AND substr(start_local,1,10)<=? AND substr(end_local,1,10)>=?"
                f" ORDER BY start_utc LIMIT ?", (device, *types, end, start, limit + 1)):
            entry: dict[str, Any] = {"type": metric, "start": start_local, "end": end_local,
                                     **json.loads(data or "{}")}
            if source:
                entry["source"] = source
            found.append(entry)
        return found[:limit], len(found) > limit


def _value(metric: str, total: Any, low: Any, mean: Any, high: Any, count: Any) -> Any:
    aggregation = METRICS.get(metric, ("", "", "stats"))[2]
    if aggregation == "sum":
        return _round(total)
    shown = {"avg": _round(mean), "min": _round(low), "max": _round(high)}
    return {key: value for key, value in shown.items() if value is not None}


def _round(value: Any) -> Any:
    if value is None:
        return None
    return round(value, 1) if abs(value) >= 10 else round(value, 2)


# --- Schema and batch apply -----------------------------------------------------------


def store_for(home: Any, clock: Callable[[], float] = time.time) -> tuple[HealthStore, str | None]:
    """The store this profile's tool reads, and the name of the profile it
    belongs to when that's another one (None for its own): its own while a
    device shares health into it, else the one another profile paired with
    the same iPhone shares with this host's other profiles
    (profile_sharing.reading_profile, which leaves out a device's row once
    the device shares nothing there or has moved on to another profile)."""
    own = HealthStore(home, clock)
    found = profile_sharing.reading_profile(home, lambda path: _synced_devices(Path(path) / FILE_NAME))
    if found is None:
        return own, None
    name, path = found
    return HealthStore(path, clock, owner=name), name


def shares_out(db: sqlite3.Connection, device_id: str) -> bool:
    """Whether the device lets this host's other profiles read its data
    (kept in meta, so the schema stays readable by older plugins)."""
    return _meta(db, OTHER_PROFILES_KEY + device_id) == "1"


def _synced_devices(path: Path) -> list[tuple[str, float, bool, bool]]:
    """The devices that have synced into the store at ``path``, for
    profile_sharing.reading_profile: (id, last synced, shares health,
    shares it with the other profiles). A device that turned every category
    off shares nothing; one that never named its categories (an older app)
    shares. Read-only: never takes the write lock, which may be another
    profile's."""
    if not path.exists():
        return []
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
    except sqlite3.DatabaseError:
        return []
    try:
        if _meta(connection, "schema") != str(SCHEMA_VERSION):
            return []
        found = []
        for device_id, last_seen, categories in connection.execute(
                "SELECT id, last_seen, categories FROM devices WHERE last_seen IS NOT NULL").fetchall():
            try:
                shares = categories is None or bool(json.loads(categories))
            except ValueError:
                shares = True
            # Held to when this host last heard from the device: a time kept before 0.195.9
            # could be as far ahead as the phone's clock ran (issue 1060).
            seen = float(last_seen or 0)
            found.append((device_id, min(_sent(connection, device_id), seen + MAX_CLOCK_SKEW_S) or seen, shares,
                          shares_out(connection, device_id)))
        return found
    except sqlite3.DatabaseError:
        return []
    finally:
        connection.close()


def _meta(db: sqlite3.Connection, key: str) -> str | None:
    try:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _sent(db: sqlite3.Connection, device_id: str) -> float:
    """When the phone computed the newest batch this device sent, or 0."""
    try:
        return float(_meta(db, SENT_KEY + device_id) or 0)
    except ValueError:
        return 0.0


def _readers_key(device_id: str) -> str:
    return f"voice_readers:{device_id}"


def _migrate(db: sqlite3.Connection, now: float) -> None:
    version = _meta(db, "schema")
    if version == str(SCHEMA_VERSION):
        return
    if version is not None:
        raise HealthError("schema", "This health store was written by a newer plugin; update the plugin", status=409)
    # One statement at a time: executescript would commit the open transaction.
    for statement in """
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS devices(
            id TEXT PRIMARY KEY, name TEXT NOT NULL,
            device_public BLOB NOT NULL, host_private BLOB NOT NULL, host_public BLOB NOT NULL, kid TEXT NOT NULL,
            created_at INTEGER NOT NULL, last_seen INTEGER, tz TEXT, categories TEXT, detailed TEXT);
        CREATE TABLE IF NOT EXISTS buckets(
            device TEXT NOT NULL, metric TEXT NOT NULL, grain TEXT NOT NULL,
            start_utc INTEGER NOT NULL, end_utc INTEGER NOT NULL, start_local TEXT NOT NULL, date TEXT NOT NULL,
            sum REAL, min REAL, avg REAL, max REAL, count INTEGER, unit TEXT NOT NULL, data TEXT, source TEXT,
            computed_at INTEGER NOT NULL,
            PRIMARY KEY(device, metric, grain, start_utc));
        CREATE INDEX IF NOT EXISTS buckets_by_date ON buckets(device, grain, metric, date);
        CREATE TABLE IF NOT EXISTS windows(
            device TEXT NOT NULL, metric TEXT NOT NULL, grain TEXT NOT NULL,
            start_utc INTEGER NOT NULL, end_utc INTEGER NOT NULL, computed_at INTEGER NOT NULL,
            PRIMARY KEY(device, metric, grain, start_utc, end_utc));
        CREATE TABLE IF NOT EXISTS events(
            device TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, metric TEXT NOT NULL,
            start_utc INTEGER NOT NULL, end_utc INTEGER NOT NULL, start_local TEXT NOT NULL, end_local TEXT NOT NULL,
            value REAL, unit TEXT, data TEXT, source TEXT, received_at INTEGER NOT NULL,
            PRIMARY KEY(device, id));
        CREATE INDEX IF NOT EXISTS events_by_time ON events(device, kind, metric, start_utc);
        CREATE TABLE IF NOT EXISTS tombstones(
            device TEXT NOT NULL, id TEXT NOT NULL, deleted_at INTEGER NOT NULL, PRIMARY KEY(device, id));
    """.split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
    db.execute("INSERT OR IGNORE INTO meta VALUES('generation', ?)", (secrets.token_hex(8),))
    db.execute("INSERT OR IGNORE INTO meta VALUES('created_at', ?)", (str(int(now)),))


_EVENT_FIELDS = frozenset({"id", "start", "end", "metric", "value", "unit", "source"})


def _real_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _list_or_empty(container: dict[str, Any], field: str) -> Any:
    """The field, or an empty list when it's missing or null. Anything else
    goes to the caller's list check as it is (0 and "" are not lists)."""
    value = container.get(field)
    return [] if value is None else value


def _apply(db: sqlite3.Connection, device_id: str, batch: dict[str, Any], now: int) -> dict[str, Any]:
    windows, events, deleted = (_list_or_empty(batch, field) for field in ("windows", "events", "deleted"))
    if not isinstance(windows, list) or not isinstance(events, list) or not isinstance(deleted, list):
        raise HealthError("malformed", "windows, events and deleted must be lists")
    if len(windows) > MAX_WINDOWS:
        raise HealthError("too_large", f"At most {MAX_WINDOWS} windows per batch", status=413)
    total = len(events) + len(deleted) + sum(
        len(window["buckets"]) for window in windows
        if isinstance(window, dict) and isinstance(window.get("buckets"), list))
    if total > MAX_ITEMS:
        raise HealthError("too_large", f"At most {MAX_ITEMS} items per batch", status=413)
    computed_at = _epoch(_parse_time(batch.get("computed_at"), "computed_at"))
    device = batch.get("device")
    if device is None:
        device = {}
    elif not isinstance(device, dict):
        raise HealthError("malformed", "device must be an object")
    tz = device.get("time_zone")
    if tz is not None and (not isinstance(tz, str) or not _TZ.match(tz)):
        raise HealthError("malformed", "device.time_zone is malformed")
    for field in ("categories", "detailed"):
        if not isinstance(_list_or_empty(batch, field), list):
            raise HealthError("malformed", f"{field} must be a list")
    # "Share with this host's other profiles"; absent means unchanged, as
    # for the categories.
    other_profiles = batch.get("other_profiles")
    if other_profiles is not None and not isinstance(other_profiles, bool):
        raise HealthError("malformed", "other_profiles must be true or false")
    # Absent means "unchanged": a batch of only deletions keeps what the
    # device said it shares.
    categories = None if batch.get("categories") is None else [
        value for value in batch["categories"] if isinstance(value, str) and value in CATEGORIES]
    detailed = None if batch.get("detailed") is None else [
        value for value in batch["detailed"] if isinstance(value, str) and value in CATEGORIES]
    # The voice modes the user lets read health on a signed-in call; absent
    # (an older Conduit, or a batch of deletions only) means unchanged.
    readers = None if batch.get("voice_readers") is None else voice_readers.parse(
        batch.get("voice_readers"), lambda message: HealthError("malformed", message), "voice_readers")

    # Validate everything before writing anything, so a bad item can't leave
    # half a batch behind. A reading the store can't keep (years of Apple
    # Health hold a few that end before they start, or run for weeks) is
    # left out and counted, never the batch with it (notifier issue 555).
    parsed_windows = [_parse_window(window, index) for index, window in enumerate(windows)]
    parsed_events, unusable = [], []
    for index, event in enumerate(events):
        try:
            parsed_events.append(_parse_event(event, index))
        except HealthError as error:
            unusable.append(str(error))
    # A deletion id the store could never have kept matches nothing: left
    # out and counted the same way.
    usable_ids = [event_id for event_id in deleted if isinstance(event_id, str) and _EVENT_ID.match(event_id)]
    unusable += [f"deleted[{index}] is malformed" for index, event_id in enumerate(deleted)
                 if not (isinstance(event_id, str) and _EVENT_ID.match(event_id))]
    deleted = usable_ids
    if unusable:
        logger.warning("conduit health: left out %d items the store can't keep (first: %s)",
                       len(unusable), unusable[0])

    replaced = skipped = 0
    for window in parsed_windows:
        newer = db.execute(
            "SELECT 1 FROM windows WHERE device=? AND metric=? AND grain=? AND start_utc<? AND end_utc>?"
            " AND computed_at>? LIMIT 1",
            (device_id, window["metric"], window["grain"], window["end"], window["start"], computed_at)).fetchone()
        if newer:
            # An older computation (a retried or replayed batch) never
            # overwrites a newer one.
            skipped += 1
            continue
        # Only this window's own range is replaced. An older window that
        # reaches past it keeps its tail until the phone sends that range
        # again, which it does for recent days on every pass.
        db.execute("DELETE FROM buckets WHERE device=? AND metric=? AND grain=? AND start_utc>=? AND start_utc<?",
                   (device_id, window["metric"], window["grain"], window["start"], window["end"]))
        db.execute("DELETE FROM windows WHERE device=? AND metric=? AND grain=? AND start_utc>=? AND end_utc<=?",
                   (device_id, window["metric"], window["grain"], window["start"], window["end"]))
        db.execute("INSERT OR REPLACE INTO windows VALUES(?,?,?,?,?,?)",
                   (device_id, window["metric"], window["grain"], window["start"], window["end"], computed_at))
        for bucket in window["buckets"]:
            db.execute(
                "INSERT OR REPLACE INTO buckets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (device_id, window["metric"], window["grain"], bucket["start_utc"], bucket["end_utc"],
                 bucket["start_local"], bucket["date"], bucket.get("sum"), bucket.get("min"), bucket.get("avg"),
                 bucket.get("max"), bucket.get("count"), window["unit"], bucket.get("data"), bucket.get("source"),
                 computed_at))
        replaced += 1

    added = duplicates = 0
    for event in parsed_events:
        if db.execute("SELECT 1 FROM tombstones WHERE device=? AND id=?", (device_id, event["id"])).fetchone():
            duplicates += 1
            continue
        cursor = db.execute(
            "INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (device_id, event["id"], event["kind"], event["metric"], event["start_utc"], event["end_utc"],
             event["start_local"], event["end_local"], event.get("value"), event.get("unit"), event.get("data"),
             event.get("source"), now))
        if cursor.rowcount:
            added += 1
        else:
            duplicates += 1
    removed = 0
    for event_id in deleted:
        removed += db.execute("DELETE FROM events WHERE device=? AND id=?", (device_id, event_id)).rowcount
        db.execute("INSERT OR IGNORE INTO tombstones VALUES(?,?,?)", (device_id, event_id, now))
    db.execute("DELETE FROM tombstones WHERE device=? AND deleted_at<?", (device_id, now - TOMBSTONE_KEPT_S))

    if other_profiles is True:
        db.execute("INSERT OR REPLACE INTO meta VALUES(?, '1')", (OTHER_PROFILES_KEY + device_id,))
    elif other_profiles is False:
        db.execute("DELETE FROM meta WHERE key=?", (OTHER_PROFILES_KEY + device_id,))
    # Held to this host's clock: a phone whose clock ran ahead when it last synced here would
    # otherwise look newer than the profile it moved to until that one caught up.
    # A stored time is first held as _synced_devices holds it, to when this host last heard from
    # the device: one kept far ahead by 0.195.8 or earlier would otherwise outrank the profile the
    # device moved to as soon as this batch, a late retry say, moves last_seen (notifier#1070).
    sent_at = min(computed_at, now + MAX_CLOCK_SKEW_S)
    stored = _sent(db, device_id)
    seen = db.execute("SELECT last_seen FROM devices WHERE id=?", (device_id,)).fetchone()
    held = min(stored, float(seen[0]) + MAX_CLOCK_SKEW_S) if seen and seen[0] is not None else stored
    if max(sent_at, held) != stored:
        db.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (SENT_KEY + device_id, str(max(sent_at, held))))
    db.execute("UPDATE devices SET last_seen=?, tz=COALESCE(?, tz), categories=COALESCE(?, categories),"
               " detailed=COALESCE(?, detailed) WHERE id=?",
               (now, tz, None if categories is None else json.dumps(categories),
                None if detailed is None else json.dumps(detailed), device_id))
    if readers is not None:
        # Kept in meta, beside the schema, so no version bump locks older
        # plugins out of this store. With the batch's time, so an older batch
        # sent again never brings back a mode the user has since turned off.
        row = db.execute("SELECT value FROM meta WHERE key=?", (_readers_key(device_id),)).fetchone()
        try:
            kept = json.loads(row[0]) if row else None
        except ValueError:
            kept = None
        kept_at = kept.get("at") if isinstance(kept, dict) and isinstance(kept.get("at"), int) else None
        kept_readers = kept.get("readers") if isinstance(kept, dict) and isinstance(kept.get("readers"), list) else []
        if kept_at is not None and computed_at == kept_at:
            # A batch from the same moment may only take modes away: which of
            # two such batches came last can't be told, and a turn-off wins.
            readers = [reader for reader in readers if reader in kept_readers]
        if kept_at is None or computed_at >= kept_at:
            db.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)",
                       (_readers_key(device_id), json.dumps({"readers": readers, "at": computed_at})))
    return {"windows": replaced, "stale_windows": skipped, "events": added, "duplicates": duplicates,
            "skipped_events": len(unusable), "deleted": len(deleted), "removed": removed}


def _parse_window(window: Any, index: int) -> dict[str, Any]:
    field = f"windows[{index}]"
    if not isinstance(window, dict):
        raise HealthError("malformed", f"{field} must be an object")
    metric, grain = window.get("metric"), window.get("grain")
    if metric not in METRICS or METRICS[metric][2] in ("event", "record"):
        raise HealthError("unknown_metric", f"{field}.metric isn't one this plugin keeps")
    category, unit, aggregation = METRICS[metric]
    if grain not in GRAINS or (grain == "night") != (aggregation == "night"):
        raise HealthError("malformed", f"{field}.grain doesn't fit {metric}")
    if window.get("unit") != unit:
        raise HealthError("bad_unit", f"{field}.unit must be {unit!r} for {metric}")
    start = _parse_time(window.get("from"), f"{field}.from")
    end = _parse_time(window.get("to"), f"{field}.to")
    if end <= start or end - start > timedelta(days=MAX_WINDOW_DAYS):
        raise HealthError("malformed", f"{field} must cover up to {MAX_WINDOW_DAYS} days, from before to")
    buckets = _list_or_empty(window, "buckets")
    if not isinstance(buckets, list):
        raise HealthError("malformed", f"{field}.buckets must be a list")
    parsed = []
    for position, bucket in enumerate(buckets):
        where = f"{field}.buckets[{position}]"
        if not isinstance(bucket, dict):
            raise HealthError("malformed", f"{where} must be an object")
        bucket_start = _parse_time(bucket.get("start"), f"{where}.start")
        bucket_end = _parse_time(bucket.get("end"), f"{where}.end")
        if bucket_start < start or bucket_start >= end or bucket_end <= bucket_start:
            raise HealthError("malformed", f"{where} must start inside its window")
        day = bucket.get("date")
        if grain != "night":
            day = bucket_start.date().isoformat()
        elif not isinstance(day, str) or not _DATE.match(day) or not _real_date(day):
            raise HealthError("malformed", f"{where}.date is the night's wake-up date, YYYY-MM-DD")
        entry: dict[str, Any] = {"start_utc": _epoch(bucket_start), "end_utc": _epoch(bucket_end),
                                 "start_local": bucket_start.isoformat(), "date": day,
                                 "source": _text(bucket.get("source"), f"{where}.source")}
        if aggregation == "sum":
            entry["sum"] = _number(bucket.get("sum"), f"{where}.sum", allow_none=False)
        elif aggregation == "stats":
            for key in ("min", "avg", "max"):
                entry[key] = _number(bucket.get(key), f"{where}.{key}")
            if entry["avg"] is None:
                raise HealthError("malformed", f"{where}.avg is required")
            count = bucket.get("count")
            if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 0):
                raise HealthError("malformed", f"{where}.count must be a whole number")
            entry["count"] = count
        else:
            data = _flat_data(bucket.get("data"), f"{where}.data")
            unknown = set(data) - set(NIGHT_FIELDS) - {"wake_count", "bedtime", "wake_time"}
            if unknown:
                raise HealthError("malformed", f"{where}.data has unknown fields")
            # Minutes and counts are numbers; only the two times are text.
            if any(isinstance(data[key], str) for key in data if key not in ("bedtime", "wake_time")):
                raise HealthError("malformed", f"{where}.data minutes must be numbers")
            if any(not isinstance(data[key], str) for key in data if key in ("bedtime", "wake_time")):
                raise HealthError("malformed", f"{where}.data bedtime and wake_time must be times")
            entry["data"] = json.dumps(data, sort_keys=True)
        parsed.append(entry)
    return {"metric": metric, "grain": grain, "unit": unit, "category": category,
            "start": _epoch(start), "end": _epoch(end), "buckets": parsed}


def _parse_event(event: Any, index: int) -> dict[str, Any]:
    field = f"events[{index}]"
    if not isinstance(event, dict):
        raise HealthError("malformed", f"{field} must be an object")
    event_id, kind, metric = event.get("id"), event.get("kind"), event.get("metric")
    if not isinstance(event_id, str) or not _EVENT_ID.match(event_id):
        raise HealthError("malformed", f"{field}.id is malformed")
    if kind not in EVENT_KINDS:
        raise HealthError("malformed", f"{field}.kind must be one of {', '.join(EVENT_KINDS)}")
    expected = {"workout": "workout", "sleep": "sleep", "cycle": "menstrual_flow"}.get(kind)
    if expected and metric != expected:
        raise HealthError("malformed", f"{field}.metric must be {expected!r}")
    if kind == "sample" and (metric not in METRICS or METRICS[metric][2] not in ("sum", "stats")):
        raise HealthError("unknown_metric", f"{field}.metric isn't one this plugin keeps")
    if kind == "record" and metric not in RECORDS:
        raise HealthError("unknown_metric", f"{field}.metric isn't a record this plugin keeps")
    start = _parse_time(event.get("start"), f"{field}.start")
    longest = MAX_RECORD_DAYS if kind == "record" else 7
    # A record may end ahead of now: an ongoing pregnancy ends on its due date.
    end = _parse_time(event.get("end"), f"{field}.end", ahead_days=longest if kind == "record" else 2)
    if end < start or end - start > timedelta(days=longest):
        raise HealthError("malformed", f"{field} must end after it starts, within {longest} days")
    entry: dict[str, Any] = {"id": event_id, "kind": kind, "metric": metric, "start_utc": _epoch(start),
                             "end_utc": _epoch(end), "start_local": start.isoformat(), "end_local": end.isoformat(),
                             "source": _text(event.get("source"), f"{field}.source")}
    data = _flat_data(event.get("data"), f"{field}.data")
    if kind == "sample":
        entry["value"] = _number(event.get("value"), f"{field}.value", allow_none=False)
        unit = METRICS[metric][1]
        if event.get("unit") != unit:
            raise HealthError("bad_unit", f"{field}.unit must be {unit!r} for {metric}")
        entry["unit"] = unit
    elif kind == "sleep":
        if data.get("stage") not in SLEEP_STAGES:
            raise HealthError("malformed", f"{field}.data.stage must be one of {', '.join(SLEEP_STAGES)}")
    elif kind == "cycle":
        if data.get("flow") not in FLOWS:
            raise HealthError("malformed", f"{field}.data.flow must be one of {', '.join(FLOWS)}")
        if set(data) - {"flow", "cycle_start"} or data.get("cycle_start", 1) not in (0, 1):
            raise HealthError("malformed", f"{field}.data holds flow and cycle_start (1 or 0) only")
    elif kind == "record":
        values = RECORD_VALUES[RECORDS[metric][1]]
        if (data.get("value") not in values) if values else ("value" in data):
            raise HealthError("malformed", f"{field}.data.value must be one of {', '.join(values)}" if values
                              else f"{field}.data has no value for {metric}")
        extras = RECORD_EXTRAS.get(metric, ())
        allowed = (("value",) if values else ()) + extras
        if set(data) - set(allowed):
            raise HealthError("malformed", f"{field}.data holds only {', '.join(allowed)}" if allowed
                              else f"{field}.data holds nothing for {metric}")
        if "protection_used" in data and data["protection_used"] not in (0, 1):
            raise HealthError("malformed", f"{field}.data.protection_used is 1 or 0")
        if isinstance(data.get("threshold"), str):
            raise HealthError("malformed", f"{field}.data.threshold is a heart rate")
        if isinstance(data.get("level"), str):
            raise HealthError("malformed", f"{field}.data.level is a sound level in dBASPL")
    elif not isinstance(data.get("activity"), str):
        raise HealthError("malformed", f"{field}.data.activity names the workout")
    entry["data"] = json.dumps(data, sort_keys=True) if data else None
    return entry


def parse_day(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _DATE.match(value):
        raise HealthError("malformed", f"{field} must be a date, YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise HealthError("malformed", f"{field} must be a real date") from None
    return value

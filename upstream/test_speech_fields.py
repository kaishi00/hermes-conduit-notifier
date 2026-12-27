"""The speech settings Conduit's Voice page writes are ones Hermes has
(hermes-conduit issue 5525: a voice saved as ``tts.xai.voice`` saved and did
nothing, since Hermes reads ``voice_id`` there). Hermes ships a default for
each of these keys, so one it renames or drops is missing here.

The keys are the apps' own: ``builtInSpeechKeys`` in hermes-conduit's
HermesVoiceConfigurationService.swift and ``BUILT_IN_SPEECH_KEYS`` in the
desktop's hermesSpeech.ts, with OpenAI's and ElevenLabs' fields and speech to
text's. Change them together."""

from __future__ import annotations

import pytest

from hermes_cli.config import DEFAULT_CONFIG

SPEECH_KEYS = {
    "tts": {
        "edge": ["voice"],
        "elevenlabs": ["voice_id", "model_id"],
        "openai": ["model", "voice"],
        "xai": ["voice_id", "language"],
        "mistral": ["model", "voice_id"],
        "minimax": ["model", "voice_id"],
        "gemini": ["model", "voice"],
        "deepinfra": ["model", "voice"],
        "kittentts": ["model", "voice"],
        "neutts": ["model"],
        "piper": ["voice"],
    },
    "stt": {
        "local": ["model", "language"],
        "openai": ["model", "language"],
        "groq": ["model", "language"],
        "mistral": ["model", "language"],
        "xai": ["model", "language"],
        "deepinfra": ["model"],
        "elevenlabs": ["model_id"],
    },
}


@pytest.mark.parametrize("kind, provider, keys", [
    (kind, provider, keys) for kind, providers in SPEECH_KEYS.items() for provider, keys in providers.items()])
def test_hermes_has_the_speech_keys_conduit_writes(kind, provider, keys):
    section = DEFAULT_CONFIG[kind].get(provider)
    assert isinstance(section, dict), f"Hermes has no {kind}.{provider} settings any more"
    missing = [key for key in keys if key not in section]
    assert not missing, f"Hermes no longer has {missing} under {kind}.{provider}; it has {sorted(section)}"

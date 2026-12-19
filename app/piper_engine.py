"""Offline local neural TTS engine powered by Piper (ONNX Runtime)."""
from __future__ import annotations

import logging
import os
import threading
import wave
from pathlib import Path

log = logging.getLogger("banglapdf.piper")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_VOICES_DIR = PROJECT_ROOT / "voices"

_VOICE_CACHE: dict[str, object] = {}
_CACHE_LOCK = threading.Lock()


def find_voice_model(model_name: str) -> Path | None:
    """Locate `<model_name>.onnx` + `<model_name>.onnx.json` in project `voices/`."""
    onnx_path = LOCAL_VOICES_DIR / f"{model_name}.onnx"
    cfg_path = LOCAL_VOICES_DIR / f"{model_name}.onnx.json"
    if onnx_path.is_file() and cfg_path.is_file():
        return onnx_path
    return None


def is_piper_available(model_name: str = "bn_BD-google-medium") -> bool:
    try:
        import piper  # noqa: F401
    except ImportError:
        return False
    return find_voice_model(model_name) is not None


def _load_voice(model_name: str):
    with _CACHE_LOCK:
        if model_name in _VOICE_CACHE:
            return _VOICE_CACHE[model_name]
        model_path = find_voice_model(model_name)
        if not model_path:
            raise FileNotFoundError(
                f"Piper voice model '{model_name}.onnx' not found in {LOCAL_VOICES_DIR}."
            )
        from piper.voice import PiperVoice

        voice = PiperVoice.load(str(model_path))
        _VOICE_CACHE[model_name] = voice
        return voice


def synthesize_piper_wav(
    text: str,
    model_name: str,
    out_wav: str,
    length_scale: float = 1.0,
) -> str:
    """Synthesize `text` completely offline using Piper and save a 22kHz WAV file."""
    voice = _load_voice(model_name)
    from piper.config import SynthesisConfig

    syn_cfg = SynthesisConfig(length_scale=max(0.5, min(2.0, length_scale)))
    parent = os.path.dirname(out_wav)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with wave.open(out_wav, "wb") as wf:
        voice.synthesize_wav(text, wf, syn_config=syn_cfg)
    if not os.path.isfile(out_wav) or os.path.getsize(out_wav) <= 44:
        raise RuntimeError("Piper produced empty audio.")
    return out_wav

"""Offline ultra-fast Bengali TTS engine powered by Indic Tiny TTS (ONNX Runtime, 22.5M params)."""
from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path

log = logging.getLogger("banglapdf.indic_tiny")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_MODEL_DIR = PROJECT_ROOT / "voices" / "indic_tiny_bn"

_ENGINE = None
_LOCK = threading.Lock()


def is_indic_tiny_available() -> bool:
    onnx_dir = LOCAL_MODEL_DIR / "onnx"
    return (
        (LOCAL_MODEL_DIR / "config.json").is_file()
        and (onnx_dir / "text_encoder.onnx").is_file()
        and (onnx_dir / "flow_decoder.onnx").is_file()
        and (onnx_dir / "vocoder.onnx").is_file()
        and (LOCAL_MODEL_DIR / "indic_tiny_tts").is_dir()
    )


def _get_engine():
    global _ENGINE
    with _LOCK:
        if _ENGINE is not None:
            return _ENGINE
        if not is_indic_tiny_available():
            raise FileNotFoundError(
                f"Indic Tiny TTS Bengali ONNX model not found in {LOCAL_MODEL_DIR}."
            )
        model_root = str(LOCAL_MODEL_DIR)
        if model_root not in sys.path:
            sys.path.insert(0, model_root)
        from indic_tiny_tts.export.onnx_infer import TinyTTSOnnx

        _ENGINE = TinyTTSOnnx.from_pretrained(model_root, threads=4)
        return _ENGINE


def synthesize_indic_tiny_wav(
    text: str,
    voice: str,
    out_wav: str,
    speed: float = 1.0,
) -> str:
    """Synthesize Bengali text offline using Indic Tiny TTS ONNX (female / male)."""
    tts = _get_engine()
    v = "male" if voice == "male" else "female"
    spd = max(0.6, min(1.8, float(speed)))
    wav = tts.synthesize(text, voice=v, speed=spd)
    parent = os.path.dirname(out_wav)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tts.save_wav(wav, out_wav)
    if not os.path.isfile(out_wav) or os.path.getsize(out_wav) <= 44:
        raise RuntimeError("Indic Tiny TTS produced empty audio.")
    return out_wav

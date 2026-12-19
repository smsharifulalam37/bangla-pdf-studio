"""Hardened gapless Bengali + English neural TTS reading machine.

Architecture highlights:
  - Curated neural voices: US Female/Male Multilingual + Indian English + Bangladeshi/Indian Bengali.
  - Packs text by UTF-8 byte length (<= 3,000 bytes) so Bengali (3 bytes/char) never triggers
    edge-tts's hidden 4,096-byte internal split.
  - Single unified retry with jitter (edge-tts internal max_retries=0) + fast-fail on DNS/offline
    + clean offline Windows SAPI fallback for English when disconnected.
  - Persistent bounded LRU disk cache under %LOCALAPPDATA%/BanglaPDFStudio/tts_cache (zero %TEMP% leaks!).
  - Atomic staging writes (immune to Windows QMediaPlayer read-lock races).
  - Live 0ms speed adjustment (QMediaPlayer.setPlaybackRate) + instant 0ms Next/Prev/Scrubber seeking.
  - Normalized, windowed boundary timeline alignment with monotonic timestamp clamping.
"""
from __future__ import annotations

import asyncio
import atexit
import bisect
import hashlib
import html
import json
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import edge_tts
from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

from .pdf_engine import bengali_ratio

log = logging.getLogger("banglapdf.tts")

BN_VOICES = {
    "Indic Tiny Offline (Bengali, Female)": "tinybn:female",
    "Indic Tiny Offline (Bengali, Male)": "tinybn:male",
    "Piper Offline (Bangladesh, Local)": "piper:bn_BD-google-medium",
    "Nabanita (Bangladesh, Cloud Female)": "bn-BD-NabanitaNeural",
    "Pradeep (Bangladesh, Cloud Male)": "bn-BD-PradeepNeural",
    "Tanishaa (India, Cloud Female)": "bn-IN-TanishaaNeural",
    "Bashkar (India, Cloud Male)": "bn-IN-BashkarNeural",
}

EN_VOICES = {
    "Piper Offline (US, Local)": "piper:en_US-lessac-medium",
    "Ava Multilingual (US, Cloud Female)": "en-US-AvaMultilingualNeural",
    "Andrew Multilingual (US, Cloud Male)": "en-US-AndrewMultilingualNeural",
    "Neerja Expressive (Indian, Cloud Female)": "en-IN-NeerjaExpressiveNeural",
    "Prabhat (Indian, Cloud Male)": "en-IN-PrabhatNeural",
}

SPEED_MAP = {
    "0.75x": ("-25%", 0.75),
    "0.9x": ("-10%", 0.90),
    "1.0x": ("+0%", 1.00),
    "1.15x": ("+15%", 1.15),
    "1.25x": ("+25%", 1.25),
    "1.5x": ("+50%", 1.50),
    "1.75x": ("+75%", 1.75),
    "2.0x": ("+100%", 2.00),
}

_MAX_SEGMENT_BYTES = 3000       # Strictly below edge-tts's 4,096 UTF-8 byte cap
_FAST_START_BYTES = 950         # ~300 Bengali chars -> starts speaking in ~1.2s
_MAX_CACHE_BYTES = 120 * 1024 * 1024  # 120 MB bounded LRU cache

_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s)\]>]+|\b[a-z0-9.-]+\.(?:com|org|net|edu|gov|io|bd|co|ai|dev)/[^\s)\]>]*",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", re.IGNORECASE)
_PAGE_NO_RE = re.compile(
    r"^(?:page\s*)?[\d০-৯]+(?:\s*(?:of|/|-)\s*[\d০-৯]+)?$",
    re.IGNORECASE,
)
_FOOTNOTE_BRACKET_RE = re.compile(r"\[\s*\d+(?:\s*[-–,]\s*\d+)*\s*\]")
_LIGATURES = str.maketrans({
    "ﬁ": "fi",
    "ﬂ": "fl",
    "ﬀ": "ff",
    "ﬃ": "ffi",
    "ﬄ": "ffl",
    "\u00ad": "",
    "\u200b": "",
    "\ufeff": "",
    "\ufffc": " ",
    "\u00a0": " ",
})
_NORM_STRIP_RE = re.compile(r"[^\w\u0980-\u09FF]+")


def _tts_cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    d = Path(base) / "BanglaPDFStudio" / "tts_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def prune_tts_cache(cache_dir: Path | None = None, max_bytes: int = _MAX_CACHE_BYTES) -> None:
    """Keep the persistent TTS cache bounded by LRU mtime (paired .mp3 + .json eviction)."""
    d = cache_dir or _tts_cache_dir()
    try:
        entries = []
        total = 0
        for p in d.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
                total += st.st_size
                # Evict audio files (paired with their .json sidecar) rather than stranding audio
                if p.suffix.lower() in (".mp3", ".wav", ".tmp"):
                    entries.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
        if total <= max_bytes:
            return
        entries.sort(key=lambda x: x[0])
        for _, sz, p in entries:
            if total <= int(max_bytes * 0.8):
                break
            try:
                p.unlink()
                total -= sz
            except OSError:
                pass
            meta = p.with_suffix(".json")
            if meta.is_file():
                try:
                    msz = meta.stat().st_size
                    meta.unlink()
                    total -= msz
                except OSError:
                    pass
    except OSError:
        pass


def clean_for_speech(text: str, skip_urls: bool = True) -> str:
    """Normalise PDF text for natural human-like narration."""
    text = html.unescape(text).translate(_LIGATURES)
    # Only rejoin lowercase word hyphenation across line breaks (preserves 2025-2026 & Bangla-English)
    text = re.sub(r"([a-z])-[ \t]*\n[ \t]*([a-z])", r"\1\2", text)
    text = re.sub(r"\s*\n\s*", " ", text)
    if skip_urls:
        # Preserve any trailing sentence punctuation right after a URL
        text = _URL_RE.sub(lambda m: m.group(0)[-1] if m.group(0)[-1] in ".,;:!?" else "", text)
        text = _EMAIL_RE.sub("", text)
    text = _FOOTNOTE_BRACKET_RE.sub("", text)
    # Strip decorative symbols without destroying C#, x < 5, or arithmetic operators
    text = re.sub(r"[|_~`^•●▪■◆◇✓★→←⇒─═│¹²³⁴⁵⁶⁷⁸⁹⁰]", " ", text)
    # Read Bengali section/decimal numbers cleanly as 'ডট' instead of mispronouncing '.'
    if bengali_ratio(text) >= 0.25:
        text = re.sub(r"(?<=[\u09E6-\u09EF])\.(?=[\u09E6-\u09EF])", " ডট ", text)
        text = re.sub(r"(?<=\d)\.(?=\d)", " ডট ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    if _PAGE_NO_RE.fullmatch(text) or re.fullmatch(r"[\d০-৯]+[.)]|[-–—.•*]+", text):
        return ""
    return text


def is_bengali_text(text: str) -> bool:
    return bengali_ratio(text) >= 0.25


def _utf8_len(s: str) -> int:
    return len(s.encode("utf-8"))


@dataclass
class SpeechSegment:
    """One continuous audio stream covering multiple PDF blocks."""

    text: str
    is_bn: bool
    spans: list[tuple[int, int, object]]  # (char_start, char_end, tag=(page_no, rect))


def pack_blocks_into_segments(
    items: list[tuple[str, object]],
    max_bytes: int = _MAX_SEGMENT_BYTES,
    skip_urls: bool = True,
    fast_start: bool = True,
    en_is_multilingual: bool = True,
) -> list[SpeechSegment]:
    """Pack consecutive PDF (text, tag) blocks into continuous byte-bounded segments."""
    segments: list[SpeechSegment] = []
    cur_parts: list[str] = []
    cur_spans: list[tuple[int, int, object]] = []
    cur_chars = 0
    cur_bytes = 0
    cur_is_bn: bool | None = None

    def flush() -> None:
        nonlocal cur_parts, cur_spans, cur_chars, cur_bytes, cur_is_bn
        if cur_parts and cur_is_bn is not None:
            segments.append(SpeechSegment(" ".join(cur_parts), cur_is_bn, cur_spans))
        cur_parts, cur_spans, cur_chars, cur_bytes, cur_is_bn = [], [], 0, 0, None

    for raw_text, tag in items:
        cleaned = clean_for_speech(raw_text, skip_urls=skip_urls)
        if not cleaned:
            continue
        # Clean trailing comma/dash before adding natural breath punctuation
        cleaned = re.sub(r"[,–—-]+$", "", cleaned).strip()
        if not cleaned:
            continue
        bn = is_bengali_text(cleaned)
        if cleaned[-1] not in "।॥.?!:;…\"'”’)":
            cleaned += "।" if bn else "."

        # Symmetric short-insert handling so brief headings/phrases don't trigger choppy switches
        if cur_is_bn is True and not bn and len(cleaned) <= 75:
            bn = True
        elif cur_is_bn is False and bn and en_is_multilingual and len(cleaned) <= 55:
            bn = False

        limit_bytes = _FAST_START_BYTES if (fast_start and not segments) else max_bytes
        piece_bytes = _utf8_len(cleaned)

        # If a single huge block exceeds limit_bytes, split on sentences first
        sub_pieces = [cleaned]
        if piece_bytes > limit_bytes:
            sents = [s.strip() for s in re.split(r"(?<=[।॥?!.])\s+", cleaned) if s.strip()]
            sub_pieces = sents if len(sents) > 1 else [cleaned]

        for piece in sub_pieces:
            p_bytes = _utf8_len(piece)
            if cur_is_bn is not None and (bn != cur_is_bn or cur_bytes + p_bytes + 1 > limit_bytes):
                flush()
                limit_bytes = _FAST_START_BYTES if (fast_start and not segments) else max_bytes

            start = cur_chars if cur_chars == 0 else cur_chars + 1
            end = start + len(piece)
            cur_parts.append(piece)
            cur_spans.append((start, end, tag))
            cur_chars = end
            cur_bytes += p_bytes + (1 if cur_bytes else 0)
            cur_is_bn = bn

    flush()
    return segments


@dataclass
class SynthResult:
    audio_path: str
    voice: str
    timeline: list[tuple[int, object]]


def _norm_with_map(text: str) -> tuple[str, list[int]]:
    """Return stripped lowercase string and exact index mapping (safe on multi-char lowercasing)."""
    chars: list[str] = []
    idx_map: list[int] = []
    for i, ch in enumerate(text):
        if ch.isalnum() or (0x0980 <= ord(ch) <= 0x09FF):
            low = ch.lower()
            chars.append(low)
            idx_map.extend([i] * len(low))
    return "".join(chars), idx_map


def _norm_needle(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum() or (0x0980 <= ord(ch) <= 0x09FF))


def _build_timeline(
    seg: SpeechSegment, boundaries: list[tuple[int, str]]
) -> list[tuple[int, object]]:
    """Map edge-tts boundary events (ms, text) to PDF block tags robustly & monotonically."""
    if not seg.spans:
        return []
    if not boundaries:
        return [(0, seg.spans[0][2])]

    norm_full, idx_map = _norm_with_map(seg.text)
    timeline: list[tuple[int, object]] = []
    norm_cursor = 0
    span_idx = 0
    n_spans = len(seg.spans)
    last_tag = None
    prev_ms = 0

    for raw_ms, btext in boundaries:
        ms = max(prev_ms, int(raw_ms))
        prev_ms = ms
        needle = _norm_needle(btext)
        if needle and norm_full:
            win_end = min(len(norm_full), norm_cursor + max(320, len(needle) * 3))
            pos = norm_full.find(needle, norm_cursor, win_end)
            used_fallback = False
            if pos == -1 and len(needle) >= 6:
                pos = norm_full.find(needle[:10], norm_cursor, win_end)
                used_fallback = True
            if pos != -1:
                raw_pos = idx_map[pos]
                advance = min(len(needle), 10) if used_fallback else len(needle)
                norm_cursor = pos + max(1, advance)
                while span_idx + 1 < n_spans and seg.spans[span_idx][1] <= raw_pos:
                    span_idx += 1

        tag = seg.spans[span_idx][2]
        if tag != last_tag:
            timeline.append((ms, tag))
            last_tag = tag

    if not timeline:
        timeline.append((0, seg.spans[0][2]))
    return timeline


def _is_offline_error(exc: Exception) -> bool:
    cur: BaseException | None = exc
    while cur is not None:
        name = type(cur).__name__
        if isinstance(cur, (socket.gaierror, ConnectionRefusedError)) or name in (
            "ClientConnectorError",
            "ClientConnectorDNSError",
            "ServerDisconnectedError",
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _offline_sapi_english(text: str, rate_pct: str, out_wav: str) -> None:
    """Zero-dependency offline fallback on Windows using System.Speech (English only)."""
    # Convert edge-tts rate string ("+25%" / "-25%") to SAPI rate (-10..+10)
    try:
        pct = int(rate_pct.replace("%", "").replace("+", ""))
    except ValueError:
        pct = 0
    sapi_rate = max(-5, min(6, round(pct / 15)))
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.Rate = {sapi_rate}; "
        "$s.SetOutputToWaveFile($env:BNPDF_WAV); "
        "$s.Speak($env:BNPDF_TXT); "
        "$s.Dispose()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        env={**os.environ, "BNPDF_WAV": out_wav, "BNPDF_TXT": text},
        capture_output=True,
        timeout=60,
        creationflags=creationflags,
    )
    if res.returncode != 0 or not os.path.isfile(out_wav) or os.path.getsize(out_wav) <= 44:
        raise RuntimeError("Offline Windows speech synthesis failed.")


async def _stream_edge_bytes(
    text: str, voice: str, rate: str, cancel_event: threading.Event | None = None
) -> tuple[bytes, list[tuple[int, str]]]:
    # max_retries=0 so retry policy & cancellation live cleanly in ONE place
    comm = edge_tts.Communicate(text, voice, rate=rate, max_retries=0, receive_timeout=20)
    boundaries: list[tuple[int, str]] = []
    audio_bytes = bytearray()
    gen = comm.stream()
    try:
        async for chunk in gen:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Synthesis cancelled.")
            ctype = chunk.get("type")
            if ctype == "audio":
                audio_bytes.extend(chunk["data"])
            elif ctype in ("WordBoundary", "SentenceBoundary"):
                ms = int(chunk.get("offset", 0) // 10_000)
                boundaries.append((ms, chunk.get("text", "")))
    finally:
        try:
            await gen.aclose()
        except Exception:
            pass
    if not audio_bytes:
        raise RuntimeError("Empty audio received from speech service")
    return bytes(audio_bytes), boundaries


def _atomic_write_bytes(path: str, data: bytes) -> str:
    """Write atomically via unique staging file; handle Windows media-player lock safely."""
    parent = os.path.dirname(path)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
    try:
        os.replace(tmp, path)
        return path
    except PermissionError:
        # Target is currently open by QMediaPlayer; serve from the clean unique file
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return path
        return tmp


def _synthesize_segment(
    seg: SpeechSegment,
    voices: list[str],
    rate: str,
    cache_dir: Path,
    cancel_event: threading.Event | None = None,
    allow_offline_fallback: bool = True,
) -> SynthResult:
    """Synthesize a continuous segment with persistent cache, jittered retry, and offline fallback."""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Synthesis cancelled.")

    primary_voice = voices[0]
    key_src = f"{primary_voice}|{rate}|{seg.text}".encode("utf-8")
    digest = hashlib.sha256(key_src).hexdigest()[:24]

    # Ultra-fast, high-accuracy offline Bengali TTS via Indic Tiny TTS (ONNX, 22.5M params)
    if primary_voice.startswith("tinybn:"):
        v_gender = primary_voice.split(":", 1)[1]
        out_wav = str(cache_dir / f"{digest}.wav")
        if os.path.isfile(out_wav) and os.path.getsize(out_wav) > 44:
            os.utime(out_wav, None)
            timeline = [(0, seg.spans[0][2])] if seg.spans else []
            return SynthResult(out_wav, primary_voice, timeline)
        from .indic_tiny_engine import synthesize_indic_tiny_wav

        try:
            pct = int(rate.replace("%", "").replace("+", ""))
        except ValueError:
            pct = 0
        speed = max(0.6, min(1.8, 1.0 + pct / 100.0))
        synthesize_indic_tiny_wav(seg.text, v_gender, out_wav, speed=speed)
        timeline = [(0, seg.spans[0][2])] if seg.spans else []
        return SynthResult(out_wav, primary_voice, timeline)

    # Fast, 100% offline local neural synthesis via Piper ONNX
    if primary_voice.startswith("piper:"):
        model_name = primary_voice.split(":", 1)[1]
        out_wav = str(cache_dir / f"{digest}.wav")
        if os.path.isfile(out_wav) and os.path.getsize(out_wav) > 44:
            os.utime(out_wav, None)
            timeline = [(0, seg.spans[0][2])] if seg.spans else []
            return SynthResult(out_wav, primary_voice, timeline)
        from .piper_engine import synthesize_piper_wav

        try:
            pct = int(rate.replace("%", "").replace("+", ""))
        except ValueError:
            pct = 0
        mult = max(0.5, min(2.0, 1.0 + pct / 100.0))
        length_scale = 1.0 / mult
        synthesize_piper_wav(seg.text, model_name, out_wav, length_scale=length_scale)
        timeline = [(0, seg.spans[0][2])] if seg.spans else []
        return SynthResult(out_wav, primary_voice, timeline)

    out_mp3 = str(cache_dir / f"{digest}.mp3")
    meta_json = str(cache_dir / f"{digest}.json")

    # Instant 0ms persistent cache hit
    if os.path.isfile(out_mp3) and os.path.getsize(out_mp3) > 0 and os.path.isfile(meta_json):
        try:
            with open(meta_json, "r", encoding="utf-8") as f:
                cached = json.load(f)
            os.utime(out_mp3, None)
            os.utime(meta_json, None)  # Refresh paired metadata LRU mtime too!
            boundaries = [(int(m), t) for m, t in cached["boundaries"]]
            timeline = _build_timeline(seg, boundaries)
            return SynthResult(out_mp3, cached["voice"], timeline)
        except Exception:
            pass

    last_err: Exception | None = None
    offline_hit = False
    # 3 attempts total: 2 on primary voice, 1 on alternate voice (never 12x storm!)
    plan = [primary_voice, primary_voice, voices[1] if len(voices) > 1 else primary_voice]
    backoffs = (0.8, 1.8, 0.0)

    for attempt, voice in enumerate(plan):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Synthesis cancelled.")
        try:
            audio_bytes, boundaries = asyncio.run(
                _stream_edge_bytes(seg.text, voice, rate, cancel_event=cancel_event)
            )
            # Only persist into primary_voice cache slot if primary_voice succeeded
            if voice == primary_voice:
                saved = _atomic_write_bytes(out_mp3, audio_bytes)
                meta_payload = json.dumps(
                    {"voice": voice, "boundaries": boundaries}, ensure_ascii=False
                ).encode("utf-8")
                _atomic_write_bytes(meta_json, meta_payload)
            else:
                alt_path = str(cache_dir / f"{digest}_alt_{uuid.uuid4().hex[:6]}.mp3")
                saved = _atomic_write_bytes(alt_path, audio_bytes)
            timeline = _build_timeline(seg, boundaries)
            return SynthResult(saved, voice, timeline)
        except Exception as e:
            last_err = e
            if _is_offline_error(e):
                offline_hit = True
                break
            delay = backoffs[attempt]
            if delay > 0:
                jittered = delay + random.uniform(0.0, 0.45)
                if cancel_event is not None:
                    if cancel_event.wait(jittered):
                        raise InterruptedError("Synthesis cancelled.")
                else:
                    time.sleep(jittered)

    # Clean offline English fallback via Windows System.Speech (zero dependencies)
    if offline_hit and allow_offline_fallback and not seg.is_bn:
        try:
            wav_path = str(cache_dir / f"offline_{uuid.uuid4().hex[:10]}.wav")
            _offline_sapi_english(seg.text, rate, wav_path)
            timeline = [(0, seg.spans[0][2])] if seg.spans else []
            return SynthResult(wav_path, "Offline-WindowsVoice", timeline)
        except Exception:
            pass

    if offline_hit:
        raise ConnectionError(
            "No internet connection detected. Neural Bengali voices require an internet connection."
        ) from last_err
    raise last_err or RuntimeError("Speech synthesis failed.")


def _strip_id3_frames(mp3_path: str) -> bytes:
    """Read raw MP3 frames, stripping any leading ID3v2 or trailing ID3v1 tag defensively."""
    with open(mp3_path, "rb") as f:
        data = f.read()
    if data[:3] == b"ID3" and len(data) >= 10:
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        data = data[10 + size :]
    if len(data) >= 128 and data[-128:-125] == b"TAG":
        data = data[:-128]
    return data


def export_items_to_mp3(
    items: list[tuple[str, object]],
    out_mp3_path: str,
    bn_voice: str,
    en_voice: str,
    rate: str = "+0%",
    skip_urls: bool = True,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> int:
    """Synthesize PDF text items and atomically save a single continuous MP3 audiobook."""
    en_multi = "Multilingual" in en_voice
    segs = pack_blocks_into_segments(
        items,
        max_bytes=_MAX_SEGMENT_BYTES,
        skip_urls=skip_urls,
        fast_start=False,
        en_is_multilingual=en_multi,
    )
    if not segs:
        raise ValueError("No readable text found to export.")

    bn_pool = [bn_voice] + [v for v in BN_VOICES.values() if v != bn_voice][:1]
    en_pool = [en_voice] + [v for v in EN_VOICES.values() if v != en_voice][:1]

    dst = os.path.abspath(out_mp3_path)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    part_path = f"{dst}.{uuid.uuid4().hex[:8]}.part"

    try:
        with tempfile.TemporaryDirectory(prefix="bnpdf_export_") as tmp_dir:
            cache_dir = Path(tmp_dir)
            with open(part_path, "wb") as out_f:
                for i, seg in enumerate(segs):
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Export cancelled.")
                    if progress_cb and not progress_cb(i, len(segs)):
                        raise InterruptedError("Export cancelled.")
                    voices = bn_pool if seg.is_bn else en_pool
                    res = _synthesize_segment(
                        seg,
                        voices,
                        rate,
                        cache_dir,
                        cancel_event=cancel_event,
                        allow_offline_fallback=False,
                    )
                    out_f.write(_strip_id3_frames(res.audio_path))
                out_f.flush()
        os.replace(part_path, dst)
        return len(segs)
    finally:
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except OSError:
                pass


class Reader(QObject):
    """Continuous gapless audiobook-style reader with live highlight, scrubber, and instant skip."""

    chunk_started = Signal(object, str)   # tag=(page_no, rect), voice_name
    progress_changed = Signal(int, int)   # position_ms, duration_ms
    state_changed = Signal(str)           # "idle" | "loading" | "playing" | "paused"
    finished = Signal()
    error = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(1.0)
        self.player.setAudioOutput(self.audio)
        self.player.mediaStatusChanged.connect(self._on_status)
        self.player.positionChanged.connect(self._on_position)
        self.player.durationChanged.connect(self._on_duration)
        self.player.errorOccurred.connect(self._on_player_error)

        self.bn_voice = "bn-BD-NabanitaNeural"
        self.en_voice = "en-US-AvaMultilingualNeural"
        self.rate = "+0%"
        self._playback_rate = 1.0
        self._cur_synth_mult = 1.0
        self.skip_urls = True

        self._cache_dir = _tts_cache_dir()
        prune_tts_cache(self._cache_dir)

        self._segments: list[SpeechSegment] = []
        self._source_items: list[tuple[str, object]] = []
        self._synth_mults: dict[int, float] = {}
        self._ready: dict[int, SynthResult] = {}
        self._pending: dict[int, tuple[int, Future]] = {}
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bnpdf_tts")
        self._cancel_event = threading.Event()
        self._closed = False

        self._pos = -1
        self._session = 0
        self._play_gen = 0
        self._active_play_gen = -1
        self.active = False
        self._paused = False
        self._pending_seek_ms: int | None = None

        self._cur_times: list[int] = []
        self._cur_tags: list[object] = []
        self._cur_voice: str = ""
        self._last_emitted_tag: object = None
        self._cur_spans: list[tuple[int, int, object]] = []
        self._cur_total_chars: int = 1

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._poll)

        atexit.register(self._atexit_cleanup)

    def _atexit_cleanup(self) -> None:
        if not self._closed:
            self._cancel_event.set()
            try:
                self._pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def close(self) -> None:
        """Cleanly cancel background synthesis, shut down thread pool, and prune cache."""
        if self._closed:
            return
        self._closed = True
        try:
            atexit.unregister(self._atexit_cleanup)
        except Exception:
            pass
        self.stop()
        self._timer.stop()
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        prune_tts_cache(self._cache_dir)

    def set_volume(self, pct: int) -> None:
        self.audio.setVolume(max(0.0, min(1.0, pct / 100.0)))

    def set_speed(self, rate_str: str, multiplier: float) -> None:
        """Apply speed change instantly (0ms) via relative playbackRate & update rate for future segments."""
        self.rate = rate_str
        self._playback_rate = max(0.5, min(2.5, multiplier))
        if self.active and self._active_play_gen == self._play_gen:
            rel = max(0.4, min(2.5, self._playback_rate / max(self._cur_synth_mult, 0.25)))
            self.player.setPlaybackRate(rel)

    def set_voices(self, bn_voice: str | None = None, en_voice: str | None = None) -> None:
        """Update voices; if actively reading, smoothly restart from the current paragraph."""
        changed = False
        if bn_voice and bn_voice != self.bn_voice:
            self.bn_voice = bn_voice
            changed = True
        if en_voice and en_voice != self.en_voice:
            self.en_voice = en_voice
            changed = True
        if changed and self.active and self._source_items:
            resume_tag = self._last_emitted_tag
            start_idx = 0
            if resume_tag is not None:
                for i, (_, tag) in enumerate(self._source_items):
                    if tag == resume_tag:
                        start_idx = i
                        break
            was_paused = self._paused
            started = self.speak(self._source_items[start_idx:])
            if started and was_paused:
                self._paused = True
                self.player.pause()
                self.state_changed.emit("paused")

    def _voice_pool(self, is_bn: bool) -> list[str]:
        if is_bn:
            primary = self.bn_voice
            alts = [v for v in BN_VOICES.values() if v != primary]
        else:
            primary = self.en_voice
            alts = [v for v in EN_VOICES.values() if v != primary]
        return [primary] + alts[:1]

    def _clear_active_media(self) -> None:
        self._play_gen += 1
        self._active_play_gen = -1
        self._pending_seek_ms = None
        self.player.stop()
        self.player.setSource(QUrl())
        self._cur_times.clear()
        self._cur_tags.clear()
        self._cur_spans.clear()
        self._cur_voice = ""
        self._cur_total_chars = 1

    def speak(self, items: list[tuple[str, object]]) -> bool:
        """Start reading `items`. Returns True if at least one speakable segment was queued."""
        self.stop()
        en_multi = "Multilingual" in self.en_voice
        segs = pack_blocks_into_segments(
            items,
            skip_urls=self.skip_urls,
            fast_start=True,
            en_is_multilingual=en_multi,
        )
        if not segs:
            return False
        self._source_items = list(items)
        self._segments = segs
        self._session += 1
        self._cancel_event = threading.Event()
        self.active = True
        self._paused = False
        self._pos = 0
        self.state_changed.emit("loading")
        self._synth(0)
        self._synth(1)
        return True

    def pause_resume(self) -> None:
        if not self.active:
            return
        if self._paused:
            self._paused = False
            if self._pos in self._ready:
                if self.player.playbackState() == QMediaPlayer.PlaybackState.PausedState:
                    self.player.play()
                    self.state_changed.emit("playing")
                else:
                    self._play_current()
            else:
                self.state_changed.emit("loading")
        else:
            self._paused = True
            self.player.pause()
            self.state_changed.emit("paused")

    def seek_ms(self, ms: int) -> None:
        if not self.active:
            return
        dur = self.player.duration()
        if dur > 0:
            self.player.setPosition(max(0, min(ms, dur)))
        else:
            self._pending_seek_ms = max(0, ms)

    def skip_next(self) -> None:
        if not self.active:
            return
        if len(self._cur_times) > 1 and self._active_play_gen == self._play_gen:
            pos_ms = self.player.position()
            idx = bisect.bisect_right(self._cur_times, pos_ms + 80)
            if idx < len(self._cur_times):
                target_ms = self._cur_times[idx]
                self._apply_seek_and_emit(target_ms, self._cur_tags[idx])
                return
        self._clear_active_media()
        self._pos += 1
        if self._pos >= len(self._segments):
            self._finish_reading()
        else:
            self._paused = False
            self._play_current()

    def skip_prev(self) -> None:
        if not self.active:
            return
        if self._active_play_gen == self._play_gen:
            pos_ms = self.player.position()
            if len(self._cur_times) > 1:
                idx = bisect.bisect_right(self._cur_times, pos_ms) - 1
                target_idx = max(0, idx - 1)
                if idx > 0 or pos_ms > 1200:
                    self._apply_seek_and_emit(self._cur_times[target_idx], self._cur_tags[target_idx])
                    return
            elif pos_ms > 1200:
                self.player.setPosition(0)
                return
        if self._pos > 0:
            self._clear_active_media()
            self._pos -= 1
            self._paused = False
            self._play_current()

    def _apply_seek_and_emit(self, target_ms: int, tag: object) -> None:
        self._last_emitted_tag = tag
        self.chunk_started.emit(tag, self._cur_voice)
        if self.player.mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.EndOfMedia,
        ):
            self.player.setPosition(target_ms)
        else:
            self._pending_seek_ms = target_ms
        if not self._paused and self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self.player.play()
            self.state_changed.emit("playing")

    def seek_to_tag_if_loaded(self, target_tag: object) -> bool:
        """If target_tag is inside the current or any already-cached segment, jump in 0ms."""
        if not self.active:
            return False
        # 1. Check currently loaded segment
        if self._active_play_gen == self._play_gen:
            for ms, tag in zip(self._cur_times, self._cur_tags):
                if tag == target_tag:
                    self._paused = False
                    self._apply_seek_and_emit(ms, tag)
                    return True
        # 2. Check other prefetched ready segments
        for seg_idx, res in self._ready.items():
            for ms, tag in res.timeline:
                if tag == target_tag:
                    self._pos = seg_idx
                    self._paused = False
                    self._play_current(start_ms=ms)
                    return True
        return False

    def stop(self) -> None:
        self.active = False
        self._paused = False
        self._session += 1
        self._cancel_event.set()
        for _, fut in self._pending.values():
            fut.cancel()
        self._pending.clear()
        self._ready.clear()
        self._synth_mults.clear()
        self._segments.clear()
        self._source_items.clear()
        self._last_emitted_tag = None
        self._timer.stop()
        self._clear_active_media()
        self.progress_changed.emit(0, 0)
        self.state_changed.emit("idle")

    def _finish_reading(self) -> None:
        self.active = False
        self._paused = False
        self._cancel_event.set()
        for _, fut in self._pending.values():
            fut.cancel()
        self._pending.clear()
        self._ready.clear()
        self._synth_mults.clear()
        self._segments.clear()
        self._source_items.clear()
        self._timer.stop()
        self._clear_active_media()
        self.progress_changed.emit(0, 0)
        self.state_changed.emit("idle")
        self.finished.emit()

    def _synth(self, idx: int) -> None:
        if self._closed or idx >= len(self._segments) or idx in self._ready or idx in self._pending:
            return
        seg = self._segments[idx]
        voices = self._voice_pool(seg.is_bn)
        # Synthesize at base +0% when playback_rate handles speed dynamically for cached reuse,
        # OR synthesize at user's chosen rate string for optimal prosody
        self._synth_mults[idx] = self._playback_rate
        fut = self._pool.submit(
            _synthesize_segment,
            seg,
            voices,
            self.rate,
            self._cache_dir,
            self._cancel_event,
            True,
        )
        self._pending[idx] = (self._session, fut)
        if not self._timer.isActive():
            self._timer.start()

    def _poll(self) -> None:
        for idx, (session, fut) in list(self._pending.items()):
            if not fut.done():
                continue
            del self._pending[idx]
            if session != self._session or not self.active:
                continue
            if fut.cancelled():
                continue
            err = fut.exception()
            if err:
                if isinstance(err, InterruptedError):
                    continue
                self.stop()
                self.error.emit(str(err))
                return
            self._on_ready(idx, fut.result())
        if not self._pending:
            self._timer.stop()

    def _on_ready(self, idx: int, res: SynthResult) -> None:
        self._ready[idx] = res
        if idx == self._pos and not self._paused and self._active_play_gen != self._play_gen:
            self._play_current()

    def _play_current(self, start_ms: int = 0) -> None:
        if not (0 <= self._pos < len(self._segments)):
            self._finish_reading()
            return
        if self._pos not in self._ready:
            self._clear_active_media()
            self.state_changed.emit("loading")
            self._synth(self._pos)
            return

        res = self._ready[self._pos]
        seg = self._segments[self._pos]
        self._play_gen += 1
        self._active_play_gen = self._play_gen
        self._cur_times = [t for t, _ in res.timeline]
        self._cur_tags = [tag for _, tag in res.timeline]
        self._cur_voice = res.voice
        self._cur_spans = seg.spans
        self._cur_total_chars = max(len(seg.text), 1)
        self._pending_seek_ms = start_ms if start_ms > 0 else None

        if self._cur_tags:
            first_tag = self._cur_tags[0]
            if start_ms > 0:
                idx = max(0, bisect.bisect_right(self._cur_times, start_ms) - 1)
                first_tag = self._cur_tags[min(idx, len(self._cur_tags) - 1)]
            self._last_emitted_tag = first_tag
            self.chunk_started.emit(first_tag, res.voice)

        self._cur_synth_mult = self._synth_mults.get(self._pos, self._playback_rate)
        rel_rate = max(0.4, min(2.5, self._playback_rate / max(self._cur_synth_mult, 0.25)))
        self.player.setSource(QUrl.fromLocalFile(res.audio_path))
        self.player.setPlaybackRate(rel_rate)
        if not self._paused:
            self.player.play()
            self.state_changed.emit("playing")
        else:
            self.state_changed.emit("paused")

        # Prefetch next segment while current plays
        self._synth(self._pos + 1)

    def _on_player_error(self, err, err_str: str) -> None:
        if self.active and self._active_play_gen == self._play_gen:
            log.error("QMediaPlayer error (%s): %s", err, err_str)
            self.stop()
            self.error.emit(f"Audio playback error: {err_str or err}")

    def _on_duration(self, dur: int) -> None:
        if self.active and dur > 0:
            self.progress_changed.emit(self.player.position(), dur)

    def _on_position(self, ms: int) -> None:
        if not self.active or self._active_play_gen != self._play_gen:
            return
        dur = self.player.duration()
        if dur > 0:
            self.progress_changed.emit(ms, dur)
        if not self._cur_spans or self._pending_seek_ms is not None:
            return
        tag = None
        if len(self._cur_times) > 1:
            idx = bisect.bisect_right(self._cur_times, ms) - 1
            if 0 <= idx < len(self._cur_tags):
                tag = self._cur_tags[idx]
        elif dur > 0:
            char_pos = int((ms / dur) * self._cur_total_chars)
            for start, end, t in self._cur_spans:
                if start <= char_pos <= end:
                    tag = t
                    break
        if tag is not None and tag != self._last_emitted_tag:
            self._last_emitted_tag = tag
            self.chunk_started.emit(tag, self._cur_voice)

    def _on_status(self, status) -> None:
        if not self.active or self._active_play_gen != self._play_gen:
            return
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            if self._pending_seek_ms is not None:
                target = self._pending_seek_ms
                self._pending_seek_ms = None
                self.player.setPosition(target)
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self.stop()
            self.error.emit("Audio file could not be decoded. Please try again.")
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._pos += 1
            if self._pos >= len(self._segments):
                self._finish_reading()
            else:
                self._play_current()

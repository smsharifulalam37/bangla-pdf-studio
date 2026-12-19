"""Crash-safe persistent settings, recent PDFs, and per-book reading positions."""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger("banglapdf.settings")

SETTINGS_PATH = Path.home() / ".banglapdf_studio.json"
_MAX_POSITIONS = 300
_MAX_RECENT_STORED = 25


def _default_data() -> dict:
    return {
        "schema_version": 1,
        "recent_files": [],
        "positions": {},  # norm_path -> {"page": int, "zoom": float, "ts": float}
        "bn_voice": "Nabanita (Bangladesh, Natural Female)",
        "en_voice": "Ava Multilingual (US, Natural Female)",
        "speed": "1.0x",
        "volume": 100,
        "reading_theme": "Original",
        "smart_skip": True,
        "auto_ocr": True,
        "sidebar_visible": True,
        "last_open_dir": "",
        "window_geometry": "",
    }


class SettingsStore:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else SETTINGS_PATH
        self._lock = threading.RLock()
        self.data: dict = _default_data()
        self.load()

    def load(self) -> None:
        with self._lock:
            self.data = _default_data()
            if not self.path.is_file():
                return
            try:
                raw = self.path.read_text(encoding="utf-8")
                loaded = json.loads(raw)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
                log.warning("Settings file unreadable (%s); backing up.", e)
                self._backup_corrupt()
                return
            if not isinstance(loaded, dict):
                self._backup_corrupt()
                return
            self._merge_validated(loaded)

    def _backup_corrupt(self) -> None:
        try:
            backup = self.path.with_suffix(self.path.suffix + ".corrupt")
            shutil.copy2(self.path, backup)
        except OSError:
            pass

    def _merge_validated(self, loaded: dict) -> None:
        defaults = _default_data()
        # Strings
        for k in ("bn_voice", "en_voice", "speed", "reading_theme", "last_open_dir", "window_geometry"):
            val = loaded.get(k)
            if isinstance(val, str):
                self.data[k] = val
        # Booleans
        for k in ("smart_skip", "auto_ocr", "sidebar_visible"):
            val = loaded.get(k)
            if isinstance(val, bool):
                self.data[k] = val
        # Volume int
        vol = loaded.get("volume", defaults["volume"])
        if isinstance(vol, (int, float)) and not isinstance(vol, bool) and math.isfinite(vol):
            self.data["volume"] = max(0, min(100, int(vol)))
        # Recent files list
        rec = loaded.get("recent_files")
        if isinstance(rec, list):
            self.data["recent_files"] = [p for p in rec if isinstance(p, str) and p.strip()][:_MAX_RECENT_STORED]
        # Positions dict
        pos = loaded.get("positions")
        if isinstance(pos, dict):
            clean_pos: dict[str, dict] = {}
            for k, v in pos.items():
                if not isinstance(k, str) or not isinstance(v, dict):
                    continue
                pg = v.get("page", 0)
                zm = v.get("zoom", 1.35)
                ts = v.get("ts", 0.0)
                try:
                    pg_i = max(0, int(pg))
                    zm_f = float(zm)
                    if not math.isfinite(zm_f):
                        zm_f = 1.35
                    zm_f = max(0.35, min(5.0, zm_f))
                    ts_f = float(ts) if isinstance(ts, (int, float)) and math.isfinite(ts) else 0.0
                except (TypeError, ValueError, OverflowError):
                    continue
                clean_pos[k] = {"page": pg_i, "zoom": round(zm_f, 2), "ts": ts_f}
            self.data["positions"] = clean_pos

    def save(self) -> None:
        with self._lock:
            payload = json.dumps(self.data, ensure_ascii=False, indent=2).encode("utf-8")
            parent = self.path.parent
            try:
                parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".bnpdf_cfg_", suffix=".tmp", dir=str(parent))
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(payload)
                        f.flush()
                        os.fsync(f.fileno())
                    for attempt in range(3):
                        try:
                            os.replace(tmp, self.path)
                            break
                        except PermissionError:
                            if attempt == 2:
                                raise
                            time.sleep(0.05)
                finally:
                    if os.path.exists(tmp):
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
            except OSError as e:
                log.warning("Failed to save settings: %s", e)

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    def record_open(self, path: str) -> None:
        if not path:
            return
        with self._lock:
            absp = os.path.abspath(path)
            key = self._key(absp)
            rec = [p for p in self.data["recent_files"] if self._key(p) != key]
            rec.insert(0, absp)
            self.data["recent_files"] = rec[:_MAX_RECENT_STORED]
            parent = str(Path(absp).parent)
            if os.path.isdir(parent):
                self.data["last_open_dir"] = parent
            self.save()

    def recent_files(self, limit: int = 10) -> list[str]:
        with self._lock:
            return [p for p in self.data["recent_files"] if os.path.isfile(p)][:limit]

    def last_dir(self) -> str:
        with self._lock:
            d = self.data.get("last_open_dir", "")
            return d if d and os.path.isdir(d) else ""

    def set_last_dir(self, path: str) -> None:
        if not path:
            return
        d = path if os.path.isdir(path) else str(Path(path).parent)
        if os.path.isdir(d):
            with self._lock:
                self.data["last_open_dir"] = d
                self.save()

    def save_position(self, path: str, page_no: int, zoom: float) -> None:
        if not path:
            return
        with self._lock:
            key = self._key(path)
            pos_map: dict = self.data["positions"]
            pos_map.pop(key, None)
            zm = float(zoom) if math.isfinite(zoom) else 1.35
            pos_map[key] = {
                "page": max(0, int(page_no)),
                "zoom": round(max(0.35, min(5.0, zm)), 2),
                "ts": time.time(),
            }
            while len(pos_map) > _MAX_POSITIONS:
                oldest_key = next(iter(pos_map))
                del pos_map[oldest_key]
            self.save()

    def get_position(self, path: str) -> tuple[int, float]:
        if not path:
            return 0, 1.35
        with self._lock:
            pos = self.data["positions"].get(self._key(path))
            if isinstance(pos, dict):
                try:
                    pg = max(0, int(pos.get("page", 0)))
                    zm = float(pos.get("zoom", 1.35))
                    if not math.isfinite(zm):
                        zm = 1.35
                    return pg, max(0.35, min(5.0, zm))
                except (TypeError, ValueError, OverflowError):
                    pass
            return 0, 1.35

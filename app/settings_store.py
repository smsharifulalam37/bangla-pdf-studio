"""Persistent user preferences, recent PDFs, and per-book reading positions."""
from __future__ import annotations

import json
import os
from pathlib import Path

SETTINGS_PATH = Path.home() / ".banglapdf_studio.json"


class SettingsStore:
    def __init__(self) -> None:
        self.data: dict = {
            "recent_files": [],        # list of file paths (most recent first)
            "positions": {},           # norm_path -> {"page": int, "zoom": float}
            "bn_voice": "Nabanita (Bangladesh, Natural Female)",
            "en_voice": "Ava Multilingual (US, Natural Female)",
            "speed": "1.0x",
            "reading_theme": "Original",
            "smart_skip": True,
            "auto_ocr": True,
        }
        self.load()

    def load(self) -> None:
        if SETTINGS_PATH.is_file():
            try:
                loaded = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                pass

    def save(self) -> None:
        try:
            SETTINGS_PATH.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    def record_open(self, path: str) -> None:
        absp = os.path.abspath(path)
        rec = [p for p in self.data.get("recent_files", []) if self._key(p) != self._key(absp)]
        rec.insert(0, absp)
        self.data["recent_files"] = rec[:10]
        self.save()

    def recent_files(self) -> list[str]:
        return [p for p in self.data.get("recent_files", []) if os.path.isfile(p)]

    def save_position(self, path: str, page_no: int, zoom: float) -> None:
        if not path:
            return
        self.data.setdefault("positions", {})[self._key(path)] = {
            "page": int(page_no),
            "zoom": round(float(zoom), 2),
        }
        self.save()

    def get_position(self, path: str) -> tuple[int, float]:
        pos = self.data.get("positions", {}).get(self._key(path))
        if isinstance(pos, dict):
            return int(pos.get("page", 0)), float(pos.get("zoom", 1.35))
        return 0, 1.35

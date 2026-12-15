"""Automatic Bengali + English OCR engine powered by Tesseract."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pymupdf

from .pdf_engine import TextBlock, clean_bengali

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_TESSDATA = PROJECT_ROOT / "tessdata"

# Indicators of broken/garbled Bengali PDFs (Bijoy/SutonnyMJ or corrupted cmap)
_BIJOY_FONTS = ("sutonny", "bijoy", "tonny", "sulekha", "bangla", "nikoshban")
_GARBLED_CHARS = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]")
# Latin extended chars that commonly appear when shaped Bengali glyphs fail ToUnicode
_MOJIBAKE_MIX = re.compile(r"[À-ÿĀ-ž]{2,}")
# Bengali vowel signs that should never start a word or appear twice in a row
_BROKEN_BN_VOWEL = re.compile(r"(?:^|\s)[\u09BE\u09BF\u09C0\u09C1\u09C2\u09C3\u09C7\u09C8\u09CB\u09CC\u09CD]")


def find_tesseract() -> str | None:
    """Locate the Tesseract executable on Windows or PATH."""
    found = shutil.which("tesseract")
    if found:
        return found
    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def find_tessdata() -> str | None:
    """Prefer project-local tessdata/ (contains ben.traineddata + eng.traineddata)."""
    if (LOCAL_TESSDATA / "ben.traineddata").is_file():
        return str(LOCAL_TESSDATA)
    exe = find_tesseract()
    if exe:
        sys_td = Path(exe).parent / "tessdata"
        if sys_td.is_dir():
            return str(sys_td)
    return None


def is_ocr_available() -> bool:
    return find_tesseract() is not None and find_tessdata() is not None


def detect_ocr_need(page: pymupdf.Page, blocks: list[TextBlock]) -> tuple[bool, str]:
    """Return (needs_ocr, reason) for a PDF page.

    Detects:
      1. Scanned or 'Microsoft Print to PDF' pages (no selectable text, only images/drawings).
      2. Legacy Bijoy/SutonnyMJ ANSI-encoded Bengali PDFs.
      3. Corrupted Unicode / broken Bengali shaping text layers.
    """
    full_text = "\n".join(b.text for b in blocks).strip()
    alpha_chars = [c for c in full_text if c.isalpha()]

    # Case 1: Empty or near-empty text layer with visual content on the page
    if len(alpha_chars) < 15:
        has_visuals = len(page.get_images()) > 0 or len(page.get_drawings()) >= 30
        if has_visuals:
            return True, "No selectable text layer (scanned or Print-to-PDF)"
        return False, ""

    # Case 2: Bijoy / SutonnyMJ legacy fonts
    font_names = " ".join(f[3].lower() for f in page.get_fonts())
    if any(bf in font_names for bf in _BIJOY_FONTS):
        # If the text has almost no real Unicode Bengali despite a Bengali legacy font
        bn_count = sum(1 for c in alpha_chars if 0x0980 <= ord(c) <= 0x09FF)
        if bn_count / max(len(alpha_chars), 1) < 0.2:
            return True, "Legacy Bijoy/SutonnyMJ font encoding detected"

    # Case 3: Corrupted ToUnicode / garbled control characters / mojibake
    bad_chars = len(_GARBLED_CHARS.findall(full_text))
    if bad_chars >= 3 or (bad_chars / max(len(full_text), 1)) > 0.02:
        return True, "Corrupted text encoding detected"

    bn_count = sum(1 for c in alpha_chars if 0x0980 <= ord(c) <= 0x09FF)
    if bn_count >= 20:
        if len(_MOJIBAKE_MIX.findall(full_text)) >= 3:
            return True, "Damaged Bengali Unicode mapping detected"
        broken_vowels = len(_BROKEN_BN_VOWEL.findall(full_text))
        words = max(len(full_text.split()), 1)
        if broken_vowels >= 4 and (broken_vowels / words) > 0.08:
            return True, "Broken Bengali character order detected"
        # Check for HTML entity artefacts like &amp; combined with broken Bengali
        if "&amp;" in full_text and broken_vowels >= 2:
            return True, "Damaged Bengali font layout detected"

    return False, ""


def ocr_page(page: pymupdf.Page, dpi: int = 180, lang: str = "ben+eng") -> list[TextBlock]:
    """Run Tesseract OCR on a single PyMuPDF page and return paragraph TextBlocks."""
    exe = find_tesseract()
    if not exe:
        raise RuntimeError(
            "Tesseract OCR is not installed. Install it via winget: "
            "winget install UB-Mannheim.TesseractOCR"
        )
    tessdata = find_tessdata()
    if not tessdata:
        raise RuntimeError("Bengali OCR model (tessdata/ben.traineddata) not found.")

    pix = page.get_pixmap(dpi=dpi, alpha=False)
    scale = 72.0 / dpi

    fd, tmp_png = tempfile.mkstemp(prefix="bnpdf_ocr_", suffix=".png")
    os.close(fd)
    try:
        pix.save(tmp_png)
        cmd = [
            exe,
            tmp_png,
            "stdout",
            "--tessdata-dir",
            tessdata,
            "-l",
            lang,
            "--oem",
            "3",
            "--psm",
            "3",
            "-c",
            "tessedit_create_tsv=1",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=90,
            creationflags=creationflags,
        )
    finally:
        try:
            os.remove(tmp_png)
        except OSError:
            pass

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Tesseract OCR failed: {err}")

    tsv = proc.stdout.decode("utf-8", errors="replace")
    return _parse_tsv_to_blocks(tsv, scale)


def _parse_tsv_to_blocks(tsv: str, scale: float) -> list[TextBlock]:
    """Group Tesseract TSV words into clean paragraph TextBlocks."""
    paragraphs: dict[tuple[int, int], dict] = {}

    for line in tsv.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) < 12:
            continue
        try:
            level = int(cols[0])
            block_num = int(cols[2])
            par_num = int(cols[3])
            line_num = int(cols[4])
            left = int(cols[6])
            top = int(cols[7])
            width = int(cols[8])
            height = int(cols[9])
            conf = float(cols[10])
        except ValueError:
            continue
        word = cols[11].strip()
        if level != 5 or not word or conf < 20:
            continue

        key = (block_num, par_num)
        entry = paragraphs.setdefault(
            key,
            {
                "lines": {},
                "x0": left,
                "y0": top,
                "x1": left + width,
                "y1": top + height,
                "heights": [],
            },
        )
        entry["lines"].setdefault(line_num, []).append(word)
        entry["x0"] = min(entry["x0"], left)
        entry["y0"] = min(entry["y0"], top)
        entry["x1"] = max(entry["x1"], left + width)
        entry["y1"] = max(entry["y1"], top + height)
        if height > 4:
            entry["heights"].append(height)

    blocks: list[TextBlock] = []
    for entry in paragraphs.values():
        text_lines = [" ".join(words) for _, words in sorted(entry["lines"].items())]
        text = clean_bengali("\n".join(text_lines)).strip()
        if not text:
            continue
        rect = pymupdf.Rect(
            entry["x0"] * scale,
            entry["y0"] * scale,
            entry["x1"] * scale,
            entry["y1"] * scale,
        )
        heights = sorted(entry["heights"])
        med_h = heights[len(heights) // 2] if heights else 14
        est_size = max(8.0, min(36.0, med_h * scale * 0.85))
        blocks.append(TextBlock(rect, text, est_size, (0.0, 0.0, 0.0)))

    blocks.sort(key=lambda b: (round(b.rect.y0 / 8), b.rect.x0))
    return blocks

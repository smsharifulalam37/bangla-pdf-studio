"""Hardened automatic Bengali + English OCR engine powered by Tesseract."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path

import pymupdf

from .pdf_engine import TextBlock, clean_bengali

log = logging.getLogger("banglapdf.ocr")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_TESSDATA = PROJECT_ROOT / "tessdata"

# Genuine legacy ANSI Bijoy/Bangla font prefixes (explicitly excluding Unicode fonts)
_BIJOY_ANSI_FONTS = (
    "sutonnymj",
    "bijoy",
    "tonnymj",
    "sulekhamj",
    "kongshomj",
    "chandrabatimj",
    "boishakhimj",
    "proshika",
    "rinkymj",
    "falgunmj",
    "nikoshban",
)
_UNICODE_BN_EXCLUSIONS = ("omj", "noto", "kalpurush", "solaiman", "nirmala", "vrinda", "banglamn", "siyam")

_GARBLED_CHARS = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]")
_PUA_CHARS = re.compile(r"[\uE000-\uF8FF]")
# Windows-1252 / Latin-1 mojibake patterns common in broken Bengali ToUnicode / Bijoy exports
_MOJIBAKE_RUN = re.compile(r"[À-ÿĀ-ž†‡‰Š‹ŒŽ™š›œŸ]{2,}")
# Bengali vowel signs that should never start a word
_BROKEN_BN_VOWEL = re.compile(r"(?:^|\s)[\u09BE\u09BF\u09C0\u09C1\u09C2\u09C3\u09C7\u09C8\u09CB\u09CC\u09CD]")

_MAX_OCR_DIM = 3600


@lru_cache(maxsize=4)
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


@lru_cache(maxsize=8)
def find_tessdata(lang: str = "ben+eng") -> str | None:
    """Return a tessdata dir that contains EVERY required language model in `lang`."""
    needed = [f"{code.strip()}.traineddata" for code in lang.split("+") if code.strip()]
    candidates: list[Path] = [LOCAL_TESSDATA]
    exe = find_tesseract()
    if exe:
        candidates.append(Path(exe).parent / "tessdata")
    env_td = os.environ.get("TESSDATA_PREFIX")
    if env_td:
        candidates.append(Path(env_td))

    for folder in candidates:
        if folder.is_dir() and all((folder / f).is_file() for f in needed):
            return str(folder)
    return None


def clear_ocr_path_cache() -> None:
    find_tesseract.cache_clear()
    find_tessdata.cache_clear()


def is_ocr_available(lang: str = "ben+eng") -> bool:
    return find_tesseract() is not None and find_tessdata(lang) is not None


def _image_coverage_ratio(page: pymupdf.Page) -> float:
    """Estimate fraction of page area covered by embedded images (including Form XObjects)."""
    page_area = max(page.rect.get_area(), 1.0)
    covered = 0.0
    try:
        rot_mat = page.rotation_matrix
        for img in page.get_images(full=True):
            xref = img[0]
            for r in page.get_image_rects(xref):
                vr = (r * rot_mat).normalize()
                covered += (vr & page.rect).get_area()
                if covered >= page_area * 0.55:
                    return min(1.0, covered / page_area)
    except Exception:
        pass
    return min(1.0, covered / page_area)


def _used_span_fonts(page: pymupdf.Page) -> set[str]:
    fonts: set[str] = set()
    try:
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for line in b.get("lines", []):
                for span in line.get("spans", []):
                    if span.get("text", "").strip():
                        fonts.add(span.get("font", "").lower())
    except Exception:
        pass
    return fonts


def detect_ocr_need(page: pymupdf.Page, blocks: list[TextBlock]) -> tuple[bool, str]:
    """Return (needs_ocr, reason) for a PDF page.

    Detects:
      1. Scanned / Print-to-PDF pages (no selectable text, or large scan image with only a tiny header/watermark).
      2. Legacy Bijoy/SutonnyMJ ANSI-encoded Bengali fonts.
      3. Pure mojibake / Private-Use-Area / corrupted ToUnicode mappings.
      4. Visually broken Bengali character ordering (e.g. legacy e-books).
    """
    full_text = "\n".join(b.text for b in blocks).strip()
    script_chars = [c for c in full_text if c.isalpha() or (0x0980 <= ord(c) <= 0x09FF)]
    bn_count = sum(1 for c in script_chars if 0x0980 <= ord(c) <= 0x09FF)

    # Case 1a: Empty / near-empty text layer with visual content
    if len(script_chars) < 15:
        if _image_coverage_ratio(page) > 0.05 or len(page.get_drawings()) >= 30:
            return True, "No selectable text layer (scanned or Print-to-PDF)"
        return False, ""

    # Case 1b: Watermarked/stamped scan (huge embedded image covering >55% of page with <120 chars of text)
    if len(script_chars) < 120 and _image_coverage_ratio(page) >= 0.55:
        return True, "Scanned image page with minimal overlay text"

    # Case 2: Actually-used legacy ANSI Bijoy/SutonnyMJ fonts
    used_fonts = _used_span_fonts(page)
    has_ansi_bijoy = any(
        any(bf in f for bf in _BIJOY_ANSI_FONTS) and not any(ex in f for ex in _UNICODE_BN_EXCLUSIONS)
        for f in used_fonts
    )
    if has_ansi_bijoy and (bn_count / max(len(script_chars), 1)) < 0.25:
        return True, "Legacy Bijoy/SutonnyMJ font encoding detected"

    # Case 3: Corrupted ToUnicode / control chars / PUA / pure mojibake (runs even when bn_count == 0!)
    bad_chars = len(_GARBLED_CHARS.findall(full_text)) + len(_PUA_CHARS.findall(full_text))
    if bad_chars >= 3 or (bad_chars / max(len(full_text), 1)) > 0.02:
        return True, "Corrupted text encoding detected"

    moji_runs = _MOJIBAKE_RUN.findall(full_text)
    if len(moji_runs) >= 4 and (sum(len(m) for m in moji_runs) / max(len(full_text), 1)) > 0.04:
        return True, "Damaged Unicode / mojibake text mapping detected"

    # Case 4: Broken visual-order Bengali vowels / conjuncts
    if bn_count >= 12:
        broken_vowels = len(_BROKEN_BN_VOWEL.findall(full_text))
        words = max(len(full_text.split()), 1)
        if broken_vowels >= 3 and (broken_vowels / words) > 0.08:
            return True, "Broken Bengali character order detected"
        if "&amp;" in full_text and broken_vowels >= 2:
            return True, "Damaged Bengali font layout detected"

    return False, ""


def _effective_dpi(page: pymupdf.Page, target_dpi: int) -> int:
    max_pt = max(page.rect.width, page.rect.height, 1.0)
    max_dpi = int((_MAX_OCR_DIM * 72.0) / max_pt)
    return max(72, min(target_dpi, max_dpi))


def _run_tesseract_png(
    png_bytes: bytes,
    lang: str = "ben+eng",
    extra_args: list[str] | None = None,
    timeout: float = 90.0,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Pipe PNG bytes into Tesseract via Popen with immediate cancellation support."""
    exe = find_tesseract()
    if not exe:
        raise RuntimeError(
            "Tesseract OCR is not installed. Install via winget: winget install UB-Mannheim.TesseractOCR"
        )
    tessdata = find_tessdata(lang)
    if not tessdata:
        raise RuntimeError(f"Required Tesseract models for '{lang}' were not found in tessdata/.")

    cmd = [
        exe,
        "stdin",
        "stdout",
        "--tessdata-dir",
        tessdata,
        "-l",
        lang,
        "--oem",
        "3",
        "--psm",
        "3",
    ]
    if extra_args:
        cmd.extend(extra_args)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )

    # Feed PNG bytes on a small helper thread so we can poll cancel_event without deadlock
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    comm_exc: list[Exception] = []

    def _communicate() -> None:
        try:
            o, e = proc.communicate(input=png_bytes)
            out_chunks.append(o)
            err_chunks.append(e)
        except Exception as exc:
            comm_exc.append(exc)

    io_thread = threading.Thread(target=_communicate, daemon=True)
    io_thread.start()

    deadline = time.monotonic() + timeout
    while io_thread.is_alive():
        if cancel_event is not None and cancel_event.is_set():
            try:
                proc.kill()
            except OSError:
                pass
            io_thread.join(timeout=1.5)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            raise InterruptedError("OCR cancelled.")
        if time.monotonic() > deadline:
            try:
                proc.kill()
            except OSError:
                pass
            io_thread.join(timeout=1.5)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            raise RuntimeError(f"Tesseract OCR timed out after {timeout:g} seconds.")
        io_thread.join(timeout=0.05)

    if proc.returncode is None:
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass
    stdout = out_chunks[0] if out_chunks else b""
    stderr = err_chunks[0] if err_chunks else b""
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        if not err and comm_exc:
            err = str(comm_exc[0])
        raise RuntimeError(f"Tesseract OCR failed: {err}")
    return stdout


def ocr_page(
    page: pymupdf.Page,
    dpi: int = 220,
    lang: str = "ben+eng",
    cancel_event: threading.Event | None = None,
) -> list[TextBlock]:
    """Run Tesseract OCR on a single PyMuPDF page and return paragraph TextBlocks."""
    # Note: in PyMuPDF 2.2, `needs_pass` stays True even AFTER authenticate(); check `is_encrypted`.
    if page.parent and page.parent.is_encrypted:
        raise RuntimeError("Cannot run OCR on a locked/encrypted PDF.")
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("OCR cancelled.")

    eff_dpi = _effective_dpi(page, dpi)
    pix = page.get_pixmap(dpi=eff_dpi, colorspace=pymupdf.csGRAY, alpha=False)
    png_bytes = pix.tobytes("png")
    del pix  # Release pixel buffer immediately before launching Tesseract

    scale = 72.0 / eff_dpi
    raw_tsv = _run_tesseract_png(
        png_bytes,
        lang=lang,
        extra_args=["-c", "tessedit_create_tsv=1"],
        cancel_event=cancel_event,
    )
    tsv = raw_tsv.decode("utf-8", errors="replace")
    return _parse_tsv_to_blocks(tsv, scale)


def ocr_page_to_pdf_bytes(
    page: pymupdf.Page,
    dpi: int = 220,
    lang: str = "ben+eng",
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Render a page through Tesseract to produce a 1-page searchable PDF."""
    eff_dpi = _effective_dpi(page, dpi)
    pix = page.get_pixmap(dpi=eff_dpi, alpha=False)
    png_bytes = pix.tobytes("png")
    del pix
    return _run_tesseract_png(
        png_bytes,
        lang=lang,
        extra_args=["-c", "tessedit_create_pdf=1"],
        cancel_event=cancel_event,
    )


def _parse_tsv_to_blocks(tsv: str, scale: float) -> list[TextBlock]:
    """Group Tesseract TSV words into clean paragraph TextBlocks preserving column order."""
    paragraphs: dict[tuple[int, int, int], dict] = {}
    line_heights: dict[tuple[int, int, int], list[int]] = {}

    rows = re.split(r"\r?\n", tsv)[1:]
    for row in rows:
        if not row:
            continue
        cols = row.split("\t", 11)
        if len(cols) < 12:
            continue
        try:
            level = int(cols[0])
            page_num = int(cols[1])
            block_num = int(cols[2])
            par_num = int(cols[3])
            line_num = int(cols[4])
            word_num = int(cols[5])
            left = int(cols[6])
            top = int(cols[7])
            width = int(cols[8])
            height = int(cols[9])
            conf = float(cols[10])
        except ValueError:
            continue

        key = (page_num, block_num, par_num)
        if level == 4 and height > 6:
            line_heights.setdefault(key, []).append(height)
            continue

        word = cols[11].strip()
        if level != 5 or not word:
            continue
        # Keep Bengali punctuation & digits even at lower confidence; drop 1-char pure noise
        if conf < 5 and len(word) <= 1 and not any(0x0980 <= ord(c) <= 0x09FF for c in word):
            continue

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
        entry["lines"].setdefault(line_num, []).append((word_num, left, word))
        entry["x0"] = min(entry["x0"], left)
        entry["y0"] = min(entry["y0"], top)
        entry["x1"] = max(entry["x1"], left + width)
        entry["y1"] = max(entry["y1"], top + height)
        if height > 8:
            entry["heights"].append(height)

    # Preserve Tesseract's native (page_num, block_num, par_num) multi-column reading order
    blocks: list[TextBlock] = []
    for key in sorted(paragraphs.keys()):
        entry = paragraphs[key]
        text_lines = []
        for _, words in sorted(entry["lines"].items()):
            words.sort(key=lambda t: (t[0], t[1]))
            text_lines.append(" ".join(w for _, _, w in words))
        text = clean_bengali("\n".join(text_lines)).strip()
        if not text:
            continue
        rect = pymupdf.Rect(
            entry["x0"] * scale,
            entry["y0"] * scale,
            entry["x1"] * scale,
            entry["y1"] * scale,
        )
        heights = sorted(line_heights.get(key) or entry["heights"])
        med_h = heights[len(heights) // 2] if heights else 18
        est_size = max(8.0, min(36.0, round(med_h * scale * 0.72, 1)))
        blocks.append(TextBlock(rect, text, est_size, (0.0, 0.0, 0.0), from_ocr=True))

    return blocks

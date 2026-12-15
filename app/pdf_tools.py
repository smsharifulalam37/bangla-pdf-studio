"""PDF utility suite: Word-to-PDF, Merge, Split/Extract, Images-to-PDF, Compress."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pymupdf


def word_to_pdf(docx_path: str, out_pdf_path: str) -> str:
    """Convert a .docx / .doc file to PDF using Microsoft Word (COM) or LibreOffice."""
    src = str(Path(docx_path).resolve())
    dst = str(Path(out_pdf_path).resolve())

    # 1. Try Microsoft Word via PowerShell COM automation (best Bengali shaping on Windows)
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$word = New-Object -ComObject Word.Application; "
        "$word.Visible = $false; "
        "try { "
        f"$doc = $word.Documents.Open('{src.replace(chr(39), chr(39)*2)}', $false, $true); "
        f"$doc.ExportAsFixedFormat('{dst.replace(chr(39), chr(39)*2)}', 17); "
        "$doc.Close($false); "
        "} finally { $word.Quit() }"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=creationflags,
    )
    if res.returncode == 0 and os.path.isfile(dst):
        return dst

    # 2. Fallback to LibreOffice if installed
    soffice = shutil.which("soffice") or (
        r"C:\Program Files\LibreOffice\program\soffice.exe"
        if os.path.isfile(r"C:\Program Files\LibreOffice\program\soffice.exe")
        else None
    )
    if soffice:
        out_dir = str(Path(dst).parent)
        res2 = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", out_dir, src],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=creationflags,
        )
        expected = Path(out_dir) / (Path(src).stem + ".pdf")
        if res2.returncode == 0 and expected.is_file():
            if str(expected.resolve()) != dst:
                shutil.move(str(expected), dst)
            return dst

    raise RuntimeError(
        "Could not convert Word document to PDF.\n"
        "Please make sure Microsoft Word or LibreOffice is installed on this PC."
    )


def merge_pdfs(pdf_paths: list[str], out_pdf_path: str) -> int:
    """Merge multiple PDF files in order into out_pdf_path. Returns total page count."""
    if len(pdf_paths) < 2:
        raise ValueError("Select at least two PDF files to merge.")
    merged = pymupdf.open()
    try:
        for path in pdf_paths:
            with pymupdf.open(path) as src:
                merged.insert_pdf(src)
        merged.save(out_pdf_path, garbage=3, deflate=True)
        return merged.page_count
    finally:
        merged.close()


def parse_page_ranges(spec: str, max_pages: int) -> list[int]:
    """Parse 1-based page spec like '1-3, 5, 7-9' into sorted 0-based indices."""
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_str, b_str = part.split("-", 1)
            a, b = int(a_str.strip()), int(b_str.strip())
            if a < 1 or b > max_pages or a > b:
                raise ValueError(f"Invalid range '{part}' (document has {max_pages} pages).")
            pages.extend(range(a - 1, b))
        else:
            p = int(part)
            if p < 1 or p > max_pages:
                raise ValueError(f"Page {p} is out of range (1–{max_pages}).")
            pages.append(p - 1)
    if not pages:
        raise ValueError("Enter at least one page number or range (e.g. 1-3, 5).")
    return pages


def extract_pages(src_pdf_path: str, page_spec: str, out_pdf_path: str) -> int:
    """Extract selected pages from src_pdf_path into a new PDF."""
    with pymupdf.open(src_pdf_path) as src:
        indices = parse_page_ranges(page_spec, src.page_count)
        out = pymupdf.open()
        try:
            for idx in indices:
                out.insert_pdf(src, from_page=idx, to_page=idx)
            out.save(out_pdf_path, garbage=3, deflate=True)
            return out.page_count
        finally:
            out.close()


def images_to_pdf(image_paths: list[str], out_pdf_path: str) -> int:
    """Combine one or more images (PNG/JPG/BMP/TIFF) into a single PDF."""
    if not image_paths:
        raise ValueError("Select at least one image.")
    out = pymupdf.open()
    try:
        for img_path in image_paths:
            with pymupdf.open(img_path) as img_doc:
                pdf_bytes = img_doc.convert_to_pdf()
            with pymupdf.open("pdf", pdf_bytes) as img_pdf:
                out.insert_pdf(img_pdf)
        out.save(out_pdf_path, garbage=3, deflate=True)
        return out.page_count
    finally:
        out.close()


def compress_pdf(src_pdf_path: str, out_pdf_path: str) -> tuple[int, int]:
    """Save a compressed copy of a PDF. Returns (original_bytes, compressed_bytes)."""
    before = os.path.getsize(src_pdf_path)
    with pymupdf.open(src_pdf_path) as doc:
        doc.save(out_pdf_path, garbage=4, deflate=True, clean=True)
    after = os.path.getsize(out_pdf_path)
    return before, after

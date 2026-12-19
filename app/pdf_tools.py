"""Hardened PDF utility suite: atomic Word->PDF, Merge, Split, Images->PDF, Compress, Export Text, PDF->Images, Searchable PDF."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import pymupdf

from . import ocr_engine

_MAX_EXTRACT_PAGES = 2000


def _atomic_save_doc(doc: pymupdf.Document, out_pdf_path: str, **save_kwargs) -> None:
    """Save `doc` to a sibling temp file, then atomically replace `out_pdf_path`."""
    dst = os.path.abspath(out_pdf_path)
    parent = Path(dst).parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bnpdf_tool_", suffix=".pdf", dir=str(parent))
    os.close(fd)
    try:
        doc.save(tmp, **save_kwargs)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _find_libreoffice() -> str | None:
    found = shutil.which("soffice")
    if found:
        return found
    for path in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if os.path.isfile(path):
            return path
    return None


def word_to_pdf(docx_path: str, out_pdf_path: str) -> str:
    """Convert a .docx / .doc file to PDF safely via Word COM or LibreOffice."""
    src = str(Path(docx_path).resolve())
    dst = str(Path(out_pdf_path).resolve())
    if not os.path.isfile(src):
        raise FileNotFoundError(f"Source Word document not found: {src}")

    parent = Path(dst).parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_dst = tempfile.mkstemp(prefix=".bnpdf_word_", suffix=".pdf", dir=str(parent))
    os.close(fd)
    os.remove(tmp_dst)  # Word/LibreOffice will create it fresh

    errors: list[str] = []
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        # 1. Microsoft Word via PowerShell COM using env vars (immune to Unicode/quote injection)
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$ErrorActionPreference = 'Stop'; "
            "$word = $null; $doc = $null; "
            "try { "
            "  $word = New-Object -ComObject Word.Application; "
            "  $word.Visible = $false; "
            "  $word.DisplayAlerts = 0; "
            "  $word.AutomationSecurity = 3; "
            "  $doc = $word.Documents.Open($env:BNPDF_SRC, $false, $true, $false, '', '', $true); "
            "  $doc.ExportAsFixedFormat($env:BNPDF_DST, 17); "
            "} finally { "
            "  if ($doc) { try { $doc.Close(0) } catch {}; [void][Runtime.InteropServices.Marshal]::ReleaseComObject($doc) } "
            "  if ($word) { try { $word.Quit(0) } catch {}; [void][Runtime.InteropServices.Marshal]::ReleaseComObject($word) } "
            "}"
        )
        env = {**os.environ, "BNPDF_SRC": src, "BNPDF_DST": tmp_dst}
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                creationflags=creationflags,
            )
            if res.returncode == 0 and os.path.isfile(tmp_dst) and os.path.getsize(tmp_dst) > 0:
                os.replace(tmp_dst, dst)
                return dst
            err_lines = [ln.strip() for ln in res.stderr.splitlines() if ln.strip()][:3]
            if err_lines:
                errors.append("Word COM: " + " | ".join(err_lines))
        except (subprocess.TimeoutExpired, OSError) as e:
            errors.append(f"Word COM: {e}")

        # 2. Fallback to LibreOffice with isolated outdir & user profile
        soffice = _find_libreoffice()
        if soffice:
            with tempfile.TemporaryDirectory(prefix="bnpdf_lo_") as lo_dir:
                profile_uri = Path(lo_dir, "profile").as_uri()
                try:
                    res2 = subprocess.run(
                        [
                            soffice,
                            f"-env:UserInstallation={profile_uri}",
                            "--headless",
                            "--norestore",
                            "--convert-to",
                            "pdf",
                            "--outdir",
                            lo_dir,
                            src,
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=90,
                        creationflags=creationflags,
                    )
                    expected = Path(lo_dir) / (Path(src).stem + ".pdf")
                    if res2.returncode == 0 and expected.is_file() and expected.stat().st_size > 0:
                        shutil.copy2(expected, tmp_dst)
                        os.replace(tmp_dst, dst)
                        return dst
                    err_lines2 = [ln.strip() for ln in res2.stderr.splitlines() if ln.strip()][:3]
                    if err_lines2:
                        errors.append("LibreOffice: " + " | ".join(err_lines2))
                except (subprocess.TimeoutExpired, OSError) as e:
                    errors.append(f"LibreOffice: {e}")

        detail = "\n".join(errors) if errors else "Neither Microsoft Word nor LibreOffice was found."
        raise RuntimeError(
            "Could not convert Word document to PDF.\n"
            "Make sure Microsoft Word or LibreOffice is installed on this PC.\n\n"
            f"Details: {detail}"
        )
    finally:
        if os.path.exists(tmp_dst):
            try:
                os.remove(tmp_dst)
            except OSError:
                pass


def merge_pdfs(pdf_paths: list[str], out_pdf_path: str) -> int:
    """Merge multiple PDF files in order into out_pdf_path atomically."""
    if len(pdf_paths) < 2:
        raise ValueError("Select at least two PDF files to merge.")
    merged = pymupdf.open()
    try:
        for path in pdf_paths:
            with pymupdf.open(path) as src:
                if src.needs_pass:
                    raise ValueError(f"'{Path(path).name}' is password-protected and cannot be merged.")
                if src.page_count == 0:
                    continue
                merged.insert_pdf(src)
        if merged.page_count == 0:
            raise ValueError("Selected PDFs contain no pages.")
        _atomic_save_doc(merged, out_pdf_path, garbage=3, deflate=True)
        return merged.page_count
    finally:
        merged.close()


def parse_page_ranges(spec: str, max_pages: int) -> list[int]:
    """Parse 1-based page spec (e.g. '1-3, 5, 7-end') into ordered 0-based indices."""
    if max_pages <= 0:
        raise ValueError("Document has no pages.")
    normalised = spec.replace("–", "-").replace("—", "-").strip()
    if not normalised:
        raise ValueError("Enter at least one page number or range (e.g. 1-3, 5).")

    pages: list[int] = []
    for raw_part in normalised.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part:
            pieces = part.split("-")
            if len(pieces) != 2:
                raise ValueError(f"Invalid range '{part}'. Use format like '1-3'.")
            a_str, b_str = pieces[0].strip().lower(), pieces[1].strip().lower()
            if not re.fullmatch(r"\d+", a_str):
                raise ValueError(f"Invalid start page '{pieces[0].strip()}' in range '{part}'.")
            a = int(a_str)
            if b_str in ("end", "last", ""):
                b = max_pages
            elif re.fullmatch(r"\d+", b_str):
                b = int(b_str)
            else:
                raise ValueError(f"Invalid end page '{pieces[1].strip()}' in range '{part}'.")
            if a < 1 or b > max_pages or a > b:
                raise ValueError(f"Range '{part}' is out of bounds (document has {max_pages} pages).")
            pages.extend(range(a - 1, b))
        else:
            low = part.lower()
            if low in ("end", "last"):
                p = max_pages
            elif re.fullmatch(r"\d+", part):
                p = int(part)
            else:
                raise ValueError(f"Invalid page number '{part}'.")
            if p < 1 or p > max_pages:
                raise ValueError(f"Page {p} is out of range (1–{max_pages}).")
            pages.append(p - 1)
        if len(pages) > _MAX_EXTRACT_PAGES:
            raise ValueError(f"Too many pages requested (maximum {_MAX_EXTRACT_PAGES}).")

    if not pages:
        raise ValueError("Enter at least one page number or range (e.g. 1-3, 5).")
    return pages


def _open_with_optional_password(path: str, password: str | None = None) -> pymupdf.Document:
    doc = pymupdf.open(path)
    if doc.needs_pass:
        if not password or not doc.authenticate(password):
            doc.close()
            raise ValueError(f"'{Path(path).name}' is password-protected.")
    return doc


def extract_pages(
    src_pdf_path: str, page_spec: str, out_pdf_path: str, password: str | None = None
) -> int:
    """Extract selected pages from src_pdf_path into out_pdf_path atomically (safe if out == src)."""
    out = pymupdf.open()
    try:
        with _open_with_optional_password(src_pdf_path, password) as src:
            indices = parse_page_ranges(page_spec, src.page_count)
            i = 0
            while i < len(indices):
                start = indices[i]
                end = start
                while i + 1 < len(indices) and indices[i + 1] == end + 1:
                    end += 1
                    i += 1
                out.insert_pdf(src, from_page=start, to_page=end)
                i += 1
        _atomic_save_doc(out, out_pdf_path, garbage=3, deflate=True)
        return out.page_count
    finally:
        out.close()


def _decode_webp_to_png(img_path: str) -> bytes:
    """Decode .webp via bundled Qt QImage (PyMuPDF 2.2 does not natively decode WebP)."""
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage

    qimg = QImage(img_path)
    if qimg.isNull():
        raise RuntimeError("Could not decode WebP image.")
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    qimg.save(buf, "PNG")
    return bytes(buf.data())


def images_to_pdf(image_paths: list[str], out_pdf_path: str, fit_a4: bool = True) -> int:
    """Combine one or more images into a single PDF atomically (no JPEG bloat, supports WebP)."""
    if not image_paths:
        raise ValueError("Select at least one image.")
    out = pymupdf.open()
    a4_w, a4_h = pymupdf.paper_size("a4")
    try:
        for img_path in image_paths:
            try:
                is_webp = img_path.lower().endswith(".webp")
                stream_bytes = _decode_webp_to_png(img_path) if is_webp else None
                pix = pymupdf.Pixmap(stream_bytes) if stream_bytes is not None else pymupdf.Pixmap(img_path)
                needs_conv = pix.n >= 5 or bool(pix.alpha)
                w, h = pix.width, pix.height
                if fit_a4:
                    pw, ph = (a4_h, a4_w) if w > h else (a4_w, a4_h)
                    page = out.new_page(width=pw, height=ph)
                    margin = 18
                    box = pymupdf.Rect(margin, margin, pw - margin, ph - margin)
                    scale = min(box.width / max(w, 1), box.height / max(h, 1))
                    rw, rh = w * scale, h * scale
                    x0 = (pw - rw) * 0.5
                    y0 = (ph - rh) * 0.5
                    dest = pymupdf.Rect(x0, y0, x0 + rw, y0 + rh)
                    if needs_conv:
                        rgb_pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                        page.insert_image(dest, pixmap=rgb_pix)
                        del rgb_pix
                    elif stream_bytes is not None:
                        page.insert_image(dest, stream=stream_bytes)
                    else:
                        # Pass original file stream directly so JPEGs are never re-encoded/bloated!
                        page.insert_image(dest, filename=img_path)
                    del pix
                else:
                    del pix
                    if stream_bytes is not None:
                        with pymupdf.open("png", stream_bytes) as img_doc:
                            pdf_bytes = img_doc.convert_to_pdf()
                    else:
                        with pymupdf.open(img_path) as img_doc:
                            pdf_bytes = img_doc.convert_to_pdf()
                    with pymupdf.open("pdf", pdf_bytes) as img_pdf:
                        out.insert_pdf(img_pdf)
            except Exception as e:
                raise RuntimeError(f"Failed to process image '{Path(img_path).name}': {e}") from e
        _atomic_save_doc(out, out_pdf_path, garbage=3, deflate=True)
        return out.page_count
    finally:
        out.close()


def compress_pdf(
    src_pdf_path: str,
    out_pdf_path: str,
    mode: str = "balanced",
    password: str | None = None,
) -> tuple[int, int]:
    """Compress a PDF atomically. Modes: 'lossless', 'balanced' (150 DPI), 'small' (110 DPI)."""
    before = os.path.getsize(src_pdf_path)
    dst = os.path.abspath(out_pdf_path)
    parent = Path(dst).parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bnpdf_comp_", suffix=".pdf", dir=str(parent))
    os.close(fd)
    try:
        with _open_with_optional_password(src_pdf_path, password) as doc:
            if mode == "balanced":
                doc.rewrite_images(dpi_threshold=180, dpi_target=150, quality=75, lossy=True, lossless=True)
            elif mode == "small":
                doc.rewrite_images(dpi_threshold=130, dpi_target=110, quality=60, lossy=True, lossless=True)
            try:
                doc.subset_fonts()
            except Exception:
                pass
            doc.save(
                tmp,
                garbage=4,
                deflate=True,
                deflate_images=True,
                deflate_fonts=True,
                use_objstms=True,
            )
        after = os.path.getsize(tmp)
        os.replace(tmp, dst)
        return before, after
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def export_text(pdf_doc, out_txt_path: str, page_indices: list[int] | None = None) -> int:
    """Export extracted/OCR Unicode Bengali & English text to a UTF-8 .txt file."""
    indices = page_indices if page_indices is not None else list(range(pdf_doc.page_count))
    parts: list[str] = []
    for pno in indices:
        txt = pdf_doc.page_text(pno).strip()
        parts.append(f"=== Page {pno + 1} ===\n\n{txt}")
    payload = "\n\n\n".join(parts) + "\n"
    dst = os.path.abspath(out_txt_path)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bnpdf_txt_", suffix=".txt", dir=str(Path(dst).parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return len(indices)


def pdf_to_images(
    src_pdf_path: str,
    out_dir: str,
    page_spec: str | None = None,
    dpi: int = 180,
    fmt: str = "png",
    password: str | None = None,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> int:
    """Render selected PDF pages to crisp PNG or JPEG images (capped at 6000px to avoid OOM)."""
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    stem = Path(src_pdf_path).stem
    ext = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    with _open_with_optional_password(src_pdf_path, password) as doc:
        indices = parse_page_ranges(page_spec, doc.page_count) if page_spec else list(range(doc.page_count))
        total = len(indices)
        for i, pno in enumerate(indices):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Image export cancelled.")
            if progress_cb:
                progress_cb(i, total, f"Rendering page {pno + 1}...")
            page = doc[pno]
            max_pt = max(page.rect.width, page.rect.height, 1.0)
            eff_dpi = max(72, min(dpi, int((6000 * 72.0) / max_pt)))
            pix = page.get_pixmap(dpi=eff_dpi, alpha=False)
            out_file = os.path.join(out_dir, f"{stem}_page_{pno + 1:03d}.{ext}")
            pix.save(out_file)
            del pix
        if progress_cb:
            progress_cb(total, total, "Done")
    return len(indices)


def bake_searchable_pdf(
    src_pdf_path: str,
    out_pdf_path: str,
    lang: str = "ben+eng",
    dpi: int = 200,
    password: str | None = None,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> int:
    """Convert a scanned/Print-to-PDF file into a real searchable PDF using Tesseract."""
    out = pymupdf.open()
    try:
        with _open_with_optional_password(src_pdf_path, password) as src:
            total = src.page_count
            if total == 0:
                raise ValueError("PDF contains no pages.")
            for i in range(total):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Searchable PDF export cancelled.")
                if progress_cb:
                    progress_cb(i, total, f"OCR converting page {i + 1} of {total}...")
                pdf_bytes = ocr_engine.ocr_page_to_pdf_bytes(
                    src[i], dpi=dpi, lang=lang, cancel_event=cancel_event
                )
                with pymupdf.open("pdf", pdf_bytes) as one:
                    out.insert_pdf(one)
        _atomic_save_doc(out, out_pdf_path, garbage=3, deflate=True)
        if progress_cb:
            progress_cb(total, total, "Done")
        return total
    finally:
        out.close()

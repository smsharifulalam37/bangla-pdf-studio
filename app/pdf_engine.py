"""Hardened PDF engine: atomic save, password support, OCR cache, column sort, Bengali-safe editing."""
from __future__ import annotations

import copy
import html
import json
import logging
import os
import re
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pymupdf

log = logging.getLogger("banglapdf.pdf")

BENGALI_RANGE = (0x0980, 0x09FF)
_DUP_SIGN = re.compile(r"([\u0981-\u0983\u09BE-\u09CC\u09D7])\1+")
# Only rejoin a hasanta split across lines when followed directly by a Bengali consonant
_HASANTA_BREAK = re.compile(r"\u09CD[ \t]*\n[ \t]*(?=[\u0995-\u09B9\u09DC-\u09DF])")

# Shaped Bengali glyphs written by MuPDF don't round-trip cleanly through PDF ToUnicode,
# so the app embeds the real Unicode text of edited blocks inside the PDF.
SIDECAR = "bnpdf_text.json"
_MAX_UNDO_BYTES = 150 * 1024 * 1024  # 150 MB cap per tab
_MAX_UNDO_ITEMS = 25
_MAX_RENDER_DIM = 6000

_WINDOWS_NIRMALA = r"C:\Windows\Fonts\Nirmala.ttc"


class PasswordRequiredError(Exception):
    """Raised when a PDF requires a password to open."""


def clean_bengali(text: str) -> str:
    """Normalise NFC and fix common Bengali PDF extraction artefacts."""
    text = unicodedata.normalize("NFC", text)
    text = _DUP_SIGN.sub(r"\1", text)
    return _HASANTA_BREAK.sub("\u09CD", text)


def bengali_ratio(text: str) -> float:
    """Fraction of script-bearing chars (letters + Bengali digits/matras) in Bengali block."""
    total = 0
    bn = 0
    for c in text:
        cp = ord(c)
        if BENGALI_RANGE[0] <= cp <= BENGALI_RANGE[1]:
            total += 1
            bn += 1
        elif c.isalpha():
            total += 1
    return (bn / total) if total else 0.0


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


@dataclass
class TextBlock:
    rect: pymupdf.Rect
    text: str
    size: float
    color: tuple[float, float, float]
    from_ocr: bool = False


def _column_aware_sort(blocks: list[TextBlock], page_width: float) -> list[TextBlock]:
    """Sort blocks in natural reading order, preserving 2-column layouts when detected."""
    if len(blocks) < 4 or page_width <= 0:
        return sorted(blocks, key=lambda t: (round(t.rect.y0 / 6), t.rect.x0))

    mid = page_width * 0.5
    left_col: list[TextBlock] = []
    right_col: list[TextBlock] = []
    spanning: list[TextBlock] = []
    for b in blocks:
        in_l = b.rect.x1 <= mid + page_width * 0.04
        in_r = b.rect.x0 >= mid - page_width * 0.04
        if in_l and not in_r:
            left_col.append(b)
        elif in_r and not in_l:
            right_col.append(b)
        else:
            spanning.append(b)

    # Genuine multi-column layout: multiple blocks clearly on both sides with vertical overlap
    if len(left_col) >= 3 and len(right_col) >= 3 and len(spanning) <= max(3, len(blocks) // 4):
        top_cut = min(x.rect.y0 for x in left_col) + 12
        top_span, other_span = [], []
        for b in spanning:
            if b.rect.y1 <= top_cut:
                top_span.append(b)
            else:
                other_span.append(b)
        top_span.sort(key=lambda t: (t.rect.y0, t.rect.x0))
        left_col.sort(key=lambda t: (t.rect.y0, t.rect.x0))
        right_col.sort(key=lambda t: (t.rect.y0, t.rect.x0))
        other_span.sort(key=lambda t: (t.rect.y0, t.rect.x0))
        return top_span + left_col + right_col + other_span

    return sorted(blocks, key=lambda t: (round(t.rect.y0 / 6), t.rect.x0))


def _font_archive() -> tuple[pymupdf.Archive | None, str]:
    """Use Nirmala UI on Windows for crisp unified Bengali+English sans-serif editing."""
    if os.path.isfile(_WINDOWS_NIRMALA):
        try:
            arch = pymupdf.Archive(os.path.dirname(_WINDOWS_NIRMALA))
            css_face = (
                "@font-face { font-family: 'BnStudioSans'; src: url('Nirmala.ttc'); } "
            )
            return arch, css_face
        except Exception:
            pass
    return None, ""


class PdfDocument:
    """Wraps a PyMuPDF document with bounded undo, OCR cache, and atomic saving."""

    def __init__(self) -> None:
        self.doc: pymupdf.Document | None = None
        self.path: str | None = None
        self.password: str | None = None
        self._was_encrypted = False
        self._memory_backed = False
        # Each undo item: (pdf_bytes, overlays_copy, ocr_cache_copy, prev_modified)
        self._undo: list[tuple[bytes, dict, dict, bool]] = []
        self._undo_bytes = 0
        self.modified = False
        self.overlays: dict[int, list[dict]] = {}
        self.ocr_cache: dict[int, list[TextBlock]] = {}
        self._raw_cache: dict[int, list[TextBlock]] = {}
        self._merged_cache: dict[int, list[TextBlock]] = {}

    # ---------- file ----------
    def open(self, path: str, password: str | None = None) -> None:
        new_doc = pymupdf.open(path)
        was_enc = bool(new_doc.needs_pass)
        try:
            if new_doc.needs_pass:
                if not password or not new_doc.authenticate(password):
                    raise PasswordRequiredError("This PDF is password-protected.")
            if new_doc.page_count <= 0:
                raise ValueError("This PDF has zero pages or is corrupted.")
        except Exception:
            new_doc.close()
            raise

        if self.doc:
            self.doc.close()
        self.doc = new_doc
        self.path = os.path.abspath(path)
        self.password = password if was_enc else None
        self._was_encrypted = was_enc
        self._memory_backed = False
        self._undo.clear()
        self._undo_bytes = 0
        self.ocr_cache.clear()
        self._raw_cache.clear()
        self._merged_cache.clear()
        self.modified = False
        self._load_sidecar()

    def close(self) -> None:
        if self.doc:
            try:
                self.doc.close()
            except Exception:
                pass
            self.doc = None
        self.password = None
        self._was_encrypted = False
        self._undo.clear()
        self._undo_bytes = 0
        self._raw_cache.clear()
        self._merged_cache.clear()

    def _load_sidecar(self) -> None:
        self.overlays = {}
        if not self.doc or SIDECAR not in self.doc.embfile_names():
            return
        try:
            raw = json.loads(self.doc.embfile_get(SIDECAR).decode("utf-8"))
            if not isinstance(raw, dict):
                return
            for k, items in raw.items():
                pno = int(k)
                if not (0 <= pno < self.doc.page_count) or not isinstance(items, list):
                    continue
                valid_items = []
                for o in items:
                    if (
                        isinstance(o, dict)
                        and isinstance(o.get("rect"), list)
                        and len(o["rect"]) == 4
                        and isinstance(o.get("text"), str)
                    ):
                        raw_c = o.get("color", [0.0, 0.0, 0.0])
                        if not isinstance(raw_c, list) or len(raw_c) < 3:
                            clean_c = [0.0, 0.0, 0.0]
                        else:
                            clean_c = [float(c) for c in raw_c[:3]]
                        valid_items.append(
                            {
                                "rect": [float(v) for v in o["rect"]],
                                "text": o["text"],
                                "size": float(o.get("size", 11.0)),
                                "color": clean_c,
                            }
                        )
                if valid_items:
                    self.overlays[pno] = valid_items
        except Exception as e:
            log.warning("Failed to parse embedded text sidecar: %s", e)
            self.overlays = {}

    def _write_sidecar(self) -> None:
        assert self.doc is not None
        # Prune empty page lists
        self.overlays = {k: v for k, v in self.overlays.items() if v}
        has_existing = SIDECAR in self.doc.embfile_names()
        if not self.overlays:
            if has_existing:
                self.doc.embfile_del(SIDECAR)
            return
        data = json.dumps(self.overlays, ensure_ascii=False).encode("utf-8")
        # PyMuPDF 2.2's embfile_upd() has an upstream bytes.m_internal bug — use del + add
        if has_existing:
            self.doc.embfile_del(SIDECAR)
        self.doc.embfile_add(
            SIDECAR, data, filename=SIDECAR, desc="BanglaPDF Studio text layer"
        )

    def save(self, path: str) -> None:
        assert self.doc is not None
        dst = os.path.abspath(path)
        self._write_sidecar()
        same_path = bool(self.path) and (_norm_path(dst) == _norm_path(self.path))
        if same_path and not self._memory_backed and not self._was_encrypted and self.doc.can_save_incrementally():
            self.doc.saveIncr()
        else:
            self._save_atomic(dst)
        self.path = dst
        self._memory_backed = False
        self.modified = False

    def _tobytes_kwargs(self, garbage: int = 0) -> dict:
        kw: dict = {"deflate": True}
        if garbage:
            kw["garbage"] = garbage
        if self._was_encrypted and self.password:
            kw["encryption"] = pymupdf.PDF_ENCRYPT_AES_256
            kw["user_pw"] = self.password
            kw["owner_pw"] = self.password
        return kw

    def _save_atomic(self, dst: str) -> None:
        """Write full PDF atomically via a temp file, preserving encryption when present."""
        assert self.doc is not None
        data = self.doc.tobytes(**self._tobytes_kwargs(garbage=3))
        parent = Path(dst).parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".bnpdf_save_", suffix=".pdf", dir=str(parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            self.doc.close()
            self.doc = None
            os.replace(tmp, dst)
            reopened = pymupdf.open(dst)
            if reopened.needs_pass and self.password:
                reopened.authenticate(self.password)
            self.doc = reopened
        except Exception:
            if self.doc is None:
                mem = pymupdf.open("pdf", data)
                if mem.needs_pass and self.password:
                    mem.authenticate(self.password)
                self.doc = mem
                self._memory_backed = True
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise

    @property
    def page_count(self) -> int:
        return self.doc.page_count if self.doc else 0

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    def metadata(self) -> dict:
        return dict(self.doc.metadata or {}) if self.doc else {}

    # ---------- rendering ----------
    def render(self, page_no: int, zoom: float, dpr: float = 1.0) -> pymupdf.Pixmap:
        assert self.doc is not None
        if not (0 <= page_no < self.doc.page_count):
            raise IndexError(f"Page {page_no} out of range")
        page = self.doc[page_no]
        scale = zoom * max(1.0, dpr)
        max_dim = max(page.rect.width, page.rect.height, 1.0)
        if max_dim * scale > _MAX_RENDER_DIM:
            scale = _MAX_RENDER_DIM / max_dim
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    def render_thumbnail(self, page_no: int, max_width: int = 128, dpr: float = 1.0) -> pymupdf.Pixmap:
        assert self.doc is not None
        page = self.doc[page_no]
        scale = (max_width * max(1.0, dpr)) / max(page.rect.width, 1.0)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    # ---------- text & OCR ----------
    def _invalidate_page_caches(self, page_no: int | None = None) -> None:
        if page_no is None:
            self._raw_cache.clear()
            self._merged_cache.clear()
        else:
            self._raw_cache.pop(page_no, None)
            self._merged_cache.pop(page_no, None)

    def raw_blocks(self, page_no: int) -> list[TextBlock]:
        """Extract native PDF text blocks (cached per page for instant hover/click)."""
        if page_no in self._raw_cache:
            return self._raw_cache[page_no]
        assert self.doc is not None
        page = self.doc[page_no]
        out: list[TextBlock] = []
        ovs = self.overlays.get(page_no, [])
        ov_rects = [pymupdf.Rect(o["rect"]) + (-1.5, -1.5, 1.5, 1.5) for o in ovs]

        rot_mat = page.rotation_matrix
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            # Standardize all public rects into visual (rotated) coordinate space
            r = (pymupdf.Rect(b["bbox"]) * rot_mat).normalize()
            center = (r.tl + r.br) * 0.5
            if any(orc.contains(r) or orc.contains(center) for orc in ov_rects):
                continue
            lines, sizes, colors = [], [], []
            for line in b["lines"]:
                lines.append("".join(s["text"] for s in line["spans"]))
                for s in line["spans"]:
                    if s["text"].strip():
                        sizes.append(round(s["size"], 1))
                        colors.append(s["color"])
            text = clean_bengali("\n".join(lines)).strip()
            if not text:
                continue
            dom_color = Counter(colors).most_common(1)[0][0] if colors else 0
            rgb = (
                ((dom_color >> 16) & 255) / 255.0,
                ((dom_color >> 8) & 255) / 255.0,
                (dom_color & 255) / 255.0,
            )
            size = Counter(sizes).most_common(1)[0][0] if sizes else 11.0
            out.append(TextBlock(r, text, size, rgb))

        for o in ovs:
            out.append(
                TextBlock(pymupdf.Rect(o["rect"]), o["text"], o["size"], tuple(o["color"]))
            )
        out = _column_aware_sort(out, page.rect.width)
        self._raw_cache[page_no] = out
        return out

    def set_ocr_blocks(self, page_no: int, blocks: list[TextBlock]) -> None:
        for b in blocks:
            b.from_ocr = True
        self.ocr_cache[page_no] = blocks
        self._merged_cache.pop(page_no, None)

    def has_ocr(self, page_no: int) -> bool:
        return page_no in self.ocr_cache

    def blocks(self, page_no: int) -> list[TextBlock]:
        """Return OCR blocks (merged with user edits) if OCR ran, else native blocks."""
        if page_no not in self.ocr_cache:
            return self.raw_blocks(page_no)
        if page_no in self._merged_cache:
            return self._merged_cache[page_no]
        assert self.doc is not None
        ovs = self.overlays.get(page_no, [])
        ov_rects = [pymupdf.Rect(o["rect"]) + (-1.5, -1.5, 1.5, 1.5) for o in ovs]
        merged: list[TextBlock] = []
        for b in self.ocr_cache[page_no]:
            center = (b.rect.tl + b.rect.br) * 0.5
            if any(orc.contains(b.rect) or orc.contains(center) for orc in ov_rects):
                continue
            merged.append(b)
        for o in ovs:
            merged.append(
                TextBlock(pymupdf.Rect(o["rect"]), o["text"], o["size"], tuple(o["color"]))
            )
        # Preserve OCR's column order when no overlays were added
        if ovs:
            merged = _column_aware_sort(merged, self.doc[page_no].rect.width)
        self._merged_cache[page_no] = merged
        return merged

    def page_text(self, page_no: int) -> str:
        return "\n\n".join(b.text for b in self.blocks(page_no))

    def get_toc(self) -> list[list]:
        return self.doc.get_toc() if self.doc else []

    def search_text(self, query: str) -> list[tuple[int, pymupdf.Rect]]:
        """Search Bengali or English text across all pages (native + edited overlays + OCR)."""
        if not self.doc or not query.strip():
            return []
        q = unicodedata.normalize("NFC", query.strip())
        q_low = q.lower()
        hits: list[tuple[int, pymupdf.Rect]] = []
        for pno in range(self.page_count):
            page_hits: list[pymupdf.Rect] = []
            if pno in self.ocr_cache:
                for blk in self.blocks(pno):
                    if q_low in unicodedata.normalize("NFC", blk.text).lower():
                        page_hits.append(blk.rect)
            else:
                rot_mat = self.doc[pno].rotation_matrix
                for r in self.doc[pno].search_for(q):
                    page_hits.append((r * rot_mat).normalize())
                # Always also check edited Bengali overlays (MuPDF search_for can't decode shaped Bengali)
                for o in self.overlays.get(pno, []):
                    if q_low in unicodedata.normalize("NFC", o["text"]).lower():
                        orect = pymupdf.Rect(o["rect"])
                        if not any(h.intersects(orect) for h in page_hits):
                            page_hits.append(orect)
                # Fallback to cleaned native blocks if search_for missed NFC/doubled-matra Bengali
                if not page_hits:
                    for blk in self.blocks(pno):
                        if q_low in unicodedata.normalize("NFC", blk.text).lower():
                            page_hits.append(blk.rect)
            for r in page_hits:
                hits.append((pno, r))
        return hits

    def block_at(self, page_no: int, x: float, y: float) -> TextBlock | None:
        pt = pymupdf.Point(x, y)
        for blk in self.blocks(page_no):
            if blk.rect.contains(pt):
                return blk
        return None

    # ---------- bounded undo & page ops ----------
    def _snapshot(self) -> None:
        assert self.doc is not None
        raw = self.doc.tobytes(**self._tobytes_kwargs())
        entry = (raw, copy.deepcopy(self.overlays), copy.deepcopy(self.ocr_cache), self.modified)
        self._undo.append(entry)
        self._undo_bytes += len(raw)
        while len(self._undo) > _MAX_UNDO_ITEMS or (
            self._undo_bytes > _MAX_UNDO_BYTES and len(self._undo) > 1
        ):
            dropped = self._undo.pop(0)
            self._undo_bytes -= len(dropped[0])

    def _open_mem_pdf(self, data: bytes) -> pymupdf.Document:
        d = pymupdf.open("pdf", data)
        if d.needs_pass and self.password:
            d.authenticate(self.password)
        return d

    def _revert_last_snapshot(self) -> None:
        if not self._undo:
            return
        data, self.overlays, self.ocr_cache, prev_mod = self._undo.pop()
        self._undo_bytes -= len(data)
        self._invalidate_page_caches()
        if self.doc:
            self.doc.close()
        self.doc = self._open_mem_pdf(data)
        self._memory_backed = True
        self.modified = prev_mod

    def undo(self) -> bool:
        if not self._undo:
            return False
        data, self.overlays, self.ocr_cache, _ = self._undo.pop()
        self._undo_bytes -= len(data)
        self._invalidate_page_caches()
        if self.doc:
            self.doc.close()
        self.doc = self._open_mem_pdf(data)
        self._memory_backed = True
        self.modified = True
        return True

    def rotate_page(self, page_no: int, delta: int = 90) -> None:
        assert self.doc is not None
        self._snapshot()
        page = self.doc[page_no]
        old_derot = page.derotation_matrix
        page.set_rotation((page.rotation + delta) % 360)
        new_rot = page.rotation_matrix
        mat = old_derot * new_rot
        # Transform existing edited overlay coordinates into the newly rotated coordinate space
        if page_no in self.overlays:
            transformed = []
            for o in self.overlays[page_no]:
                r = (pymupdf.Rect(o["rect"]) * mat).normalize() & page.rect
                if not r.is_empty:
                    transformed.append({**o, "rect": list(r)})
            self.overlays[page_no] = transformed
        self.ocr_cache.pop(page_no, None)
        self._invalidate_page_caches(page_no)
        self.modified = True

    def delete_page(self, page_no: int) -> None:
        assert self.doc is not None
        if self.page_count <= 1:
            raise ValueError("Cannot delete the only page in the document.")
        self._snapshot()
        self.doc.delete_page(page_no)
        self.overlays = {
            (k - 1 if k > page_no else k): v
            for k, v in self.overlays.items()
            if k != page_no
        }
        self.ocr_cache = {
            (k - 1 if k > page_no else k): v
            for k, v in self.ocr_cache.items()
            if k != page_no
        }
        self._invalidate_page_caches()
        self.modified = True

    # ---------- editing ----------
    @staticmethod
    def _sample_bg_color(page: pymupdf.Page, rect: pymupdf.Rect) -> tuple[float, float, float]:
        """Sample border pixels around rect so OCR redaction matches tinted/paper backgrounds."""
        try:
            clip = (rect + (-2, -2, 2, 2)) & page.rect
            if clip.is_empty:
                return (1.0, 1.0, 1.0)
            pix = page.get_pixmap(clip=clip, dpi=72, alpha=False)
            if pix.width < 2 or pix.height < 2:
                return (1.0, 1.0, 1.0)
            samples = []
            for x in range(pix.width):
                samples.append(pix.pixel(x, 0))
                samples.append(pix.pixel(x, pix.height - 1))
            for y in range(pix.height):
                samples.append(pix.pixel(0, y))
                samples.append(pix.pixel(pix.width - 1, y))
            # Pick the brightest quartile (paper/cell background, avoiding dark text edges)
            samples.sort(key=lambda rgb: rgb[0] + rgb[1] + rgb[2])
            bg = samples[int(len(samples) * 0.85)]
            return (bg[0] / 255.0, bg[1] / 255.0, bg[2] / 255.0)
        except Exception:
            return (1.0, 1.0, 1.0)

    @staticmethod
    def _html(text: str, size: float, color: tuple[float, float, float]) -> tuple[str, str, pymupdf.Archive | None]:
        r, g, b = (max(0, min(255, round(c * 255))) for c in color)
        body = html.escape(text).replace("\n", "<br>")
        arch, face = _font_archive()
        family = "'BnStudioSans', sans-serif" if arch else "sans-serif"
        css = (
            f"{face}"
            f"* {{font-family: {family}; font-size: {size}px; "
            f"color: rgb({r},{g},{b}); line-height: 1.25; white-space: pre-wrap;}}"
        )
        return body, css, arch

    def replace_block(
        self,
        page_no: int,
        rect: pymupdf.Rect,
        new_text: str,
        size: float,
        color: tuple[float, float, float],
    ) -> None:
        assert self.doc is not None
        self._snapshot()
        try:
            page = self.doc[page_no]
            clipped = rect & page.rect
            if clipped.is_empty:
                raise ValueError("Selected text region is outside the page bounds.")
            bg = self._sample_bg_color(page, clipped)
            # draw_rect and add_redact_annot operate in unrotated page space
            unrot_box = (clipped * page.derotation_matrix).normalize()
            unrot_bounds = (page.rect * page.derotation_matrix).normalize()
            if page_no in self.ocr_cache:
                page.draw_rect((unrot_box + (-1, -1, 1, 1)) & unrot_bounds, color=bg, fill=bg)
            else:
                page.add_redact_annot(unrot_box & unrot_bounds, fill=bg)
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                )
            center_rect = clipped + (-1, -1, 1, 1)
            self.overlays[page_no] = [
                o for o in self.overlays.get(page_no, [])
                if not center_rect.contains(
                    (pymupdf.Rect(o["rect"]).tl + pymupdf.Rect(o["rect"]).br) * 0.5
                )
            ]
            self._insert(page_no, page, clipped, new_text, size, color, shrink=True)
        except Exception:
            self._revert_last_snapshot()
            raise

    def add_text(
        self,
        page_no: int,
        x: float,
        y: float,
        text: str,
        size: float,
        color: tuple[float, float, float],
    ) -> None:
        assert self.doc is not None
        self._snapshot()
        try:
            page = self.doc[page_no]
            pr = page.rect
            # Ensure a valid non-inverted placement box even near right/bottom page margins
            x0 = max(pr.x0 + 8, min(x, pr.x1 - 120))
            y0 = max(pr.y0 + 8, min(y, pr.y1 - max(size * 2, 28)))
            rect = pymupdf.Rect(x0, y0, pr.x1 - 18, pr.y1 - 12)
            self._insert(page_no, page, rect, text, size, color, shrink=False, tight_width=True)
        except Exception:
            self._revert_last_snapshot()
            raise

    @staticmethod
    def _span_signatures(page: pymupdf.Page) -> set[tuple[int, int, int, int, str]]:
        sigs: set[tuple[int, int, int, int, str]] = set()
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for line in b.get("lines", []):
                for s in line.get("spans", []):
                    bb = s["bbox"]
                    sigs.add((round(bb[0]), round(bb[1]), round(bb[2]), round(bb[3]), s["text"]))
        return sigs

    def _insert(
        self,
        page_no: int,
        page: pymupdf.Page,
        rect: pymupdf.Rect,
        text: str,
        size: float,
        color: tuple[float, float, float],
        shrink: bool = True,
        tight_width: bool = False,
    ) -> None:
        body, css, arch = self._html(text, size, color)
        pr = page.rect
        vis_target = pymupdf.Rect(
            max(pr.x0, rect.x0),
            max(pr.y0, rect.y0),
            min(pr.x1 - 4, rect.x1 + 2),
            min(pr.y1 - 4, rect.y1 + size),
        )
        if vis_target.width < 12 or vis_target.height < 8:
            raise ValueError("Target area is too small to place text.")

        derot = page.derotation_matrix
        rot = page.rotation_matrix
        unrot_bounds = (pr * derot).normalize()
        unrot_target = (vis_target * derot).normalize() & unrot_bounds
        if unrot_target.width < 8 or unrot_target.height < 8:
            raise ValueError("Target area is too small to place text.")

        before_sigs = self._span_signatures(page) if tight_width else set()
        spare, scale = page.insert_htmlbox(
            unrot_target,
            body,
            css=css,
            archive=arch,
            rotate=page.rotation,
            scale_low=0.5 if shrink else 1,
        )
        if spare < 0:
            raise ValueError(
                "Text does not fit inside this box. Shorten the text or reduce the font size."
            )

        used_y1 = min(vis_target.y1, max(vis_target.y0 + size * scale, vis_target.y1 - spare))
        used = pymupdf.Rect(vis_target.x0, vis_target.y0, vis_target.x1, used_y1)
        if tight_width:
            after_sigs = self._span_signatures(page) - before_sigs
            if after_sigs:
                union: pymupdf.Rect | None = None
                for x0, y0, x1, y1, _ in after_sigs:
                    vr = (pymupdf.Rect(x0, y0, x1, y1) * rot).normalize()
                    union = vr if union is None else (union | vr)
                if union is not None:
                    used = (union + (-1, -1, 2, 2)) & vis_target
            else:
                # Safe conservative fallback width (never stretches across the whole page!)
                longest = max((len(ln) for ln in text.splitlines()), default=1)
                est_w = min(vis_target.width, max(36.0, longest * size * scale * 0.65 + 10.0))
                used = pymupdf.Rect(vis_target.x0, vis_target.y0, vis_target.x0 + est_w, used_y1)

        self.overlays.setdefault(page_no, []).append(
            {
                "rect": list(used),
                "text": text,
                "size": round(size * scale, 1),
                "color": list(color),
            }
        )
        self._invalidate_page_caches(page_no)
        self.modified = True

"""PDF loading, rendering, OCR caching, page operations, and Bengali-safe editing."""
from __future__ import annotations

import copy
import html
import json
import re
from dataclasses import dataclass

import pymupdf

BENGALI_RANGE = (0x0980, 0x09FF)
_DUP_SIGN = re.compile(r"([\u0981-\u0983\u09BE-\u09CC\u09D7])\1+")
_HASANTA_BREAK = re.compile(r"\u09CD\s*\n\s*")

# Shaped Bengali glyphs written by MuPDF don't map back to Unicode cleanly,
# so the app stores the real Unicode text of edited/OCR'd blocks inside the PDF.
SIDECAR = "bnpdf_text.json"


def clean_bengali(text: str) -> str:
    """Fix common extraction artefacts (doubled vowel signs, split conjuncts)."""
    text = _DUP_SIGN.sub(r"\1", text)
    return _HASANTA_BREAK.sub("\u09CD", text)


def bengali_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    bn = sum(1 for c in letters if BENGALI_RANGE[0] <= ord(c) <= BENGALI_RANGE[1])
    return bn / len(letters)


@dataclass
class TextBlock:
    rect: pymupdf.Rect
    text: str
    size: float
    color: tuple[float, float, float]
    from_ocr: bool = False


class PdfDocument:
    """Wraps a PyMuPDF document with undo stack, OCR cache, and text sidecar."""

    def __init__(self) -> None:
        self.doc: pymupdf.Document | None = None
        self.path: str | None = None
        self._undo: list[tuple[bytes, dict, dict]] = []
        self.modified = False
        self.overlays: dict[int, list[dict]] = {}
        self.ocr_cache: dict[int, list[TextBlock]] = {}
        self._raw_cache: dict[int, list[TextBlock]] = {}

    # ---------- file ----------
    def open(self, path: str) -> None:
        if self.doc:
            self.doc.close()
        self.doc = pymupdf.open(path)
        self.path = path
        self._undo.clear()
        self.ocr_cache.clear()
        self._raw_cache.clear()
        self.modified = False
        self._load_sidecar()

    def _load_sidecar(self) -> None:
        self.overlays = {}
        if SIDECAR in self.doc.embfile_names():
            try:
                raw = json.loads(self.doc.embfile_get(SIDECAR).decode("utf-8"))
                self.overlays = {int(k): v for k, v in raw.items()}
            except Exception:
                self.overlays = {}

    def _write_sidecar(self) -> None:
        if not self.overlays:
            return
        data = json.dumps(self.overlays, ensure_ascii=False).encode("utf-8")
        if SIDECAR in self.doc.embfile_names():
            self.doc.embfile_upd(SIDECAR, data)
        else:
            self.doc.embfile_add(
                SIDECAR, data, filename=SIDECAR, desc="BanglaPDF Studio text layer"
            )

    def save(self, path: str) -> None:
        assert self.doc is not None
        self._write_sidecar()
        if path == self.path:
            if self.doc.can_save_incrementally():
                self.doc.saveIncr()
            else:
                self._save_over(path)
        else:
            self.doc.save(path, garbage=3, deflate=True)
            self.path = path
        self.modified = False

    def _save_over(self, path: str) -> None:
        data = self.doc.tobytes(garbage=3, deflate=True)
        self.doc.close()
        with open(path, "wb") as f:
            f.write(data)
        self.doc = pymupdf.open(path)

    @property
    def page_count(self) -> int:
        return self.doc.page_count if self.doc else 0

    # ---------- rendering ----------
    def render(self, page_no: int, zoom: float) -> pymupdf.Pixmap:
        page = self.doc[page_no]
        return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)

    def render_thumbnail(self, page_no: int, max_width: int = 128) -> pymupdf.Pixmap:
        page = self.doc[page_no]
        scale = max_width / max(page.rect.width, 1)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

    # ---------- text & OCR ----------
    def raw_blocks(self, page_no: int) -> list[TextBlock]:
        """Extract native PDF text blocks (cached per page for instant hover/click)."""
        if page_no in self._raw_cache:
            return self._raw_cache[page_no]
        page = self.doc[page_no]
        out: list[TextBlock] = []
        ovs = self.overlays.get(page_no, [])
        ov_rects = [pymupdf.Rect(o["rect"]) + (-2, -2, 2, 2) for o in ovs]
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            r = pymupdf.Rect(b["bbox"])
            if any(orc.contains(r) or orc.contains((r.tl + r.br) / 2) for orc in ov_rects):
                continue
            lines, sizes, color = [], [], 0
            for line in b["lines"]:
                lines.append("".join(s["text"] for s in line["spans"]))
                for s in line["spans"]:
                    if s["text"].strip():
                        sizes.append(s["size"])
                        color = s["color"]
            text = clean_bengali("\n".join(lines)).strip()
            if not text:
                continue
            rgb = (
                ((color >> 16) & 255) / 255,
                ((color >> 8) & 255) / 255,
                (color & 255) / 255,
            )
            size = max(set(sizes), key=sizes.count) if sizes else 11
            out.append(TextBlock(r, text, size, rgb))
        for o in ovs:
            out.append(
                TextBlock(pymupdf.Rect(o["rect"]), o["text"], o["size"], tuple(o["color"]))
            )
        out.sort(key=lambda t: (round(t.rect.y0 / 6), t.rect.x0))
        self._raw_cache[page_no] = out
        return out

    def set_ocr_blocks(self, page_no: int, blocks: list[TextBlock]) -> None:
        for b in blocks:
            b.from_ocr = True
        self.ocr_cache[page_no] = blocks

    def has_ocr(self, page_no: int) -> bool:
        return page_no in self.ocr_cache

    def blocks(self, page_no: int) -> list[TextBlock]:
        """Return OCR blocks (merged with user edits) if OCR ran, else native blocks."""
        if page_no in self.ocr_cache:
            ovs = self.overlays.get(page_no, [])
            ov_rects = [pymupdf.Rect(o["rect"]) + (-2, -2, 2, 2) for o in ovs]
            merged = [
                b for b in self.ocr_cache[page_no]
                if not any(orc.intersects(b.rect) for orc in ov_rects)
            ]
            for o in ovs:
                merged.append(
                    TextBlock(pymupdf.Rect(o["rect"]), o["text"], o["size"], tuple(o["color"]))
                )
            merged.sort(key=lambda t: (round(t.rect.y0 / 6), t.rect.x0))
            return merged
        return self.raw_blocks(page_no)

    def page_text(self, page_no: int) -> str:
        return "\n\n".join(b.text for b in self.blocks(page_no))

    def get_toc(self) -> list[list]:
        """Return PDF outline/bookmarks: [[level, title, 1-based page], ...]."""
        return self.doc.get_toc() if self.doc else []

    def search_text(self, query: str) -> list[tuple[int, pymupdf.Rect]]:
        """Search Bengali or English text across all pages (including OCR cache)."""
        if not self.doc or not query.strip():
            return []
        q = query.strip()
        q_low = q.lower()
        hits: list[tuple[int, pymupdf.Rect]] = []
        for pno in range(self.page_count):
            if pno in self.ocr_cache:
                for blk in self.blocks(pno):
                    if q_low in blk.text.lower():
                        hits.append((pno, blk.rect))
            else:
                rects = self.doc[pno].search_for(q)
                if rects:
                    for r in rects:
                        hits.append((pno, r))
                else:
                    # Fallback to cleaned blocks / overlays (handles edited Bengali blocks)
                    for blk in self.blocks(pno):
                        if q_low in blk.text.lower():
                            hits.append((pno, blk.rect))
        return hits

    def block_at(self, page_no: int, x: float, y: float) -> TextBlock | None:
        pt = pymupdf.Point(x, y)
        for blk in self.blocks(page_no):
            if blk.rect.contains(pt):
                return blk
        return None

    # ---------- undo & page ops ----------
    def _snapshot(self) -> None:
        self._undo.append(
            (self.doc.tobytes(), copy.deepcopy(self.overlays), copy.deepcopy(self.ocr_cache))
        )
        if len(self._undo) > 30:
            self._undo.pop(0)

    def undo(self) -> bool:
        if not self._undo:
            return False
        data, self.overlays, self.ocr_cache = self._undo.pop()
        self._raw_cache.clear()
        self.doc.close()
        self.doc = pymupdf.open("pdf", data)
        self.modified = True
        return True

    def rotate_page(self, page_no: int, delta: int = 90) -> None:
        self._snapshot()
        page = self.doc[page_no]
        page.set_rotation((page.rotation + delta) % 360)
        self.ocr_cache.pop(page_no, None)
        self._raw_cache.pop(page_no, None)
        self.modified = True

    def delete_page(self, page_no: int) -> None:
        if self.page_count <= 1:
            raise ValueError("Cannot delete the only page in the document.")
        self._snapshot()
        self.doc.delete_page(page_no)
        # Shift overlay and OCR page indices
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
        self._raw_cache.clear()
        self.modified = True

    # ---------- editing ----------
    @staticmethod
    def _html(text: str, size: float, color: tuple[float, float, float]) -> tuple[str, str]:
        r, g, b = (int(c * 255) for c in color)
        body = html.escape(text).replace("\n", "<br>")
        css = (
            f"* {{font-family: sans-serif; font-size: {size}px; "
            f"color: rgb({r},{g},{b}); line-height: 1.25;}}"
        )
        return body, css

    def replace_block(
        self,
        page_no: int,
        rect: pymupdf.Rect,
        new_text: str,
        size: float,
        color: tuple[float, float, float],
    ) -> None:
        self._snapshot()
        page = self.doc[page_no]
        # For OCR'd / shape-only pages, paint a clean white cover over drawings/images too
        if page_no in self.ocr_cache:
            page.draw_rect(rect + (-1, -1, 1, 1), color=(1, 1, 1), fill=(1, 1, 1))
        else:
            page.add_redact_annot(rect, fill=(1, 1, 1))
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            )
        self.overlays[page_no] = [
            o for o in self.overlays.get(page_no, [])
            if not pymupdf.Rect(o["rect"]).intersects(rect)
        ]
        self._insert(page_no, page, rect, new_text, size, color)

    def add_text(
        self,
        page_no: int,
        x: float,
        y: float,
        text: str,
        size: float,
        color: tuple[float, float, float],
    ) -> None:
        self._snapshot()
        page = self.doc[page_no]
        rect = pymupdf.Rect(x, y, page.rect.x1 - 36, page.rect.y1 - 18)
        self._insert(page_no, page, rect, text, size, color, shrink=False)

    def _insert(self, page_no, page, rect, text, size, color, shrink=True) -> None:
        body, css = self._html(text, size, color)
        target = pymupdf.Rect(rect.x0, rect.y0, rect.x1 + 2, rect.y1 + size)
        spare, _ = page.insert_htmlbox(target, body, css=css, scale_low=0.5 if shrink else 1)
        if spare < 0:
            raise ValueError(
                "Text does not fit inside this box. Shorten the text or reduce the font size."
            )
        used = pymupdf.Rect(target.x0, target.y0, target.x1, max(target.y0 + size, target.y1 - spare))
        self.overlays.setdefault(page_no, []).append(
            {"rect": list(used), "text": text, "size": size, "color": list(color)}
        )
        self._raw_cache.pop(page_no, None)
        self.modified = True

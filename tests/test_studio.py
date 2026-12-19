"""Comprehensive unit & integration test suite for BanglaPDF Studio v1.0."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pymupdf
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

from app import ocr_engine, pdf_tools
from app.main_window import ClickableSlider, MainWindow
from app.pdf_engine import (
    PasswordRequiredError,
    PdfDocument,
    SIDECAR,
    TextBlock,
    _column_aware_sort,
    bengali_ratio,
    clean_bengali,
)
from app.settings_store import SettingsStore
from app.tts_engine import (
    BN_VOICES,
    EN_VOICES,
    Reader,
    SpeechSegment,
    _build_timeline,
    _synthesize_segment,
    clean_for_speech,
    export_items_to_mp3,
    pack_blocks_into_segments,
)

_QT_APP = QApplication.instance() or QApplication(sys.argv)


def _make_sample_pdf(path: str, pages: int = 2, password: str | None = None) -> str:
    doc = pymupdf.open()
    for i in range(pages):
        p = doc.new_page()
        p.insert_htmlbox(
            pymupdf.Rect(50, 50, 540, 130),
            f"<p style='font-size:15px'>পেজ {i + 1}: আমার সোনার বাংলা, আমি তোমায় ভালোবাসি।</p>",
        )
        p.insert_htmlbox(
            pymupdf.Rect(50, 160, 540, 240),
            f"<p style='font-size:13px'>English paragraph on page {i + 1} for testing Search and Read Aloud.</p>",
        )
    if password:
        doc.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=password, owner_pw="owner123")
    else:
        doc.save(path)
    doc.close()
    return path


def _make_scanned_pdf(path: str, rotate: int = 0, password: str | None = None) -> str:
    tmp = pymupdf.open()
    p = tmp.new_page(width=595, height=320)
    p.insert_htmlbox(
        pymupdf.Rect(40, 40, 550, 140),
        "<p style='font-size:20px'>বাংলাদেশ একটি সুন্দর দেশ।</p>",
    )
    p.insert_htmlbox(
        pymupdf.Rect(40, 160, 550, 250),
        "<p style='font-size:18px'>BanglaPDF Studio Automatic OCR Test 2026.</p>",
    )
    pix = p.get_pixmap(dpi=200, alpha=False)
    img_bytes = pix.tobytes("png")
    tmp.close()

    scan = pymupdf.open()
    sp = scan.new_page(width=595, height=320)
    sp.insert_image(sp.rect, stream=img_bytes)
    if rotate:
        sp.set_rotation(rotate)
    if password:
        scan.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=password, owner_pw="owner123")
    else:
        scan.save(path)
    scan.close()
    return path


class TestPdfEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="bnpdf_t_pdf_")
        self.tmp = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_edit_double_save_undo_save_and_search(self) -> None:
        pdf_path = _make_sample_pdf(str(self.tmp / "doc.pdf"), pages=2)
        p = PdfDocument()
        p.open(pdf_path)

        blk = p.blocks(0)[0]
        p.replace_block(0, blk.rect, "সম্পাদিত বাংলা: ক্ষমতা, স্বপ্ন, যুক্তাক্ষর।", 14.0, (0, 0, 0))
        p.save(pdf_path)

        # 2nd edit + save (verifies PyMuPDF 2.2 embfile_del+add fix)
        blk2 = p.blocks(0)[0]
        p.replace_block(0, blk2.rect, "দ্বিতীয়বার সম্পাদিত বাংলা লেখা: বিজ্ঞান ও প্রযুক্তি।", 14.0, (0.1, 0.2, 0.8))
        p.save(pdf_path)
        p.close()

        q = PdfDocument()
        q.open(pdf_path)
        self.assertIn("বিজ্ঞান ও প্রযুক্তি", q.page_text(0))
        hits = q.search_text("বিজ্ঞান")
        self.assertTrue(len(hits) >= 1 and hits[0][0] == 0)

        # Undo + save (verifies _memory_backed doesn't crash saveIncr!)
        q.add_text(0, 520, 780, "মার্জিন টেস্ট", 12, (0.8, 0, 0))
        self.assertTrue(q.undo())
        q.save(pdf_path)
        q.close()

    def test_rotated_page_no_duplicate_blocks_and_empty_sidecar_cleanup(self) -> None:
        pdf_path = _make_sample_pdf(str(self.tmp / "rot.pdf"), pages=2)
        p = PdfDocument()
        p.open(pdf_path)
        blk = p.blocks(0)[0]
        p.replace_block(0, blk.rect, "REPLACED_HEADING", 14, (0, 0, 0))
        p.save(pdf_path)
        self.assertIn(SIDECAR, p.doc.embfile_names())

        # Rotate 90°: visual-space standardized raw_blocks must NOT duplicate REPLACED_HEADING
        p.rotate_page(0, 90)
        texts_after = [b.text for b in p.blocks(0)]
        self.assertEqual(texts_after.count("REPLACED_HEADING"), 1)

        # Delete page 0 -> empty overlays MUST delete stale SIDECAR on save
        p.delete_page(0)
        p.save(pdf_path)
        self.assertNotIn(SIDECAR, p.doc.embfile_names())
        self.assertEqual(p.page_count, 1)
        p.close()

    def test_add_text_tight_bbox_preserves_right_column_and_column_sort(self) -> None:
        pdf_path = str(self.tmp / "twocol.pdf")
        doc = pymupdf.open()
        pg = doc.new_page(width=595, height=842)
        pg.insert_htmlbox(pymupdf.Rect(50, 50, 180, 90), "<p>LeftCol</p>")
        pg.insert_htmlbox(pymupdf.Rect(350, 50, 500, 90), "<p>RightCol</p>")
        doc.save(pdf_path)
        doc.close()

        p = PdfDocument()
        p.open(pdf_path)
        p.add_text(0, 50, 62, "Added", 12, (0, 0, 0))
        texts = " ".join(b.text for b in p.blocks(0))
        self.assertIn("Added", texts)
        self.assertIn("RightCol", texts)
        p.close()

        # Centered narrow block must NOT be duplicated by _column_aware_sort
        fake_blocks = [
            TextBlock(pymupdf.Rect(40, 100 + i * 30, 220, 120 + i * 30), f"L{i}", 11, (0, 0, 0))
            for i in range(3)
        ] + [
            TextBlock(pymupdf.Rect(340, 100 + i * 30, 520, 120 + i * 30), f"R{i}", 11, (0, 0, 0))
            for i in range(3)
        ] + [
            TextBlock(pymupdf.Rect(285, 800, 310, 820), "PAGE_NUM", 10, (0, 0, 0))
        ]
        ordered = _column_aware_sort(fake_blocks, 595.0)
        self.assertEqual(len(ordered), 7)
        self.assertEqual([b.text for b in ordered].count("PAGE_NUM"), 1)

    def test_password_protected_pdf_preserves_encryption_on_save(self) -> None:
        enc_path = _make_sample_pdf(str(self.tmp / "secret.pdf"), pages=1, password="bn123")
        p = PdfDocument()
        with self.assertRaises(PasswordRequiredError):
            p.open(enc_path)
        p.open(enc_path, password="bn123")
        p.add_text(0, 60, 300, "গোপন নোট", 12, (0, 0, 0))
        p.save(enc_path)
        p.close()

        # Must STILL require password after atomic save!
        p2 = PdfDocument()
        with self.assertRaises(PasswordRequiredError):
            p2.open(enc_path)
        p2.open(enc_path, password="bn123")
        self.assertIn("গোপন নোট", p2.page_text(0))
        p2.close()

    def test_bengali_ratio_and_clean(self) -> None:
        self.assertGreater(bengali_ratio("২০২৬ সাল"), 0.9)
        self.assertEqual(clean_bengali("পূূর্ণ কন্\nট্রোল"), "পূর্ণ কন্ট্রোল")


class TestOcrEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="bnpdf_t_ocr_")
        self.tmp = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_availability_ocr_cancellation_and_encrypted_unlocked_ocr(self) -> None:
        self.assertTrue(ocr_engine.is_ocr_available("ben+eng"))
        scan_path = _make_scanned_pdf(str(self.tmp / "scan.pdf"), password="pw9")
        with pymupdf.open(scan_path) as d:
            self.assertTrue(d.authenticate("pw9"))
            # Unlocked encrypted PDF MUST succeed in ocr_page (PyMuPDF keeps needs_pass=1!)
            needed, reason = ocr_engine.detect_ocr_need(d[0], [])
            self.assertTrue(needed, reason)
            blocks = ocr_engine.ocr_page(d[0])
            full = " ".join(b.text for b in blocks)
            self.assertIn("BanglaPDF", full)
            self.assertIn("বাংলাদেশ", full)

            ev = threading.Event()
            ev.set()
            with self.assertRaises(InterruptedError):
                ocr_engine.ocr_page(d[0], cancel_event=ev)

    def test_rotated_scan_coverage_and_pure_mojibake(self) -> None:
        rot_scan = _make_scanned_pdf(str(self.tmp / "rot_scan.pdf"), rotate=90)
        with pymupdf.open(rot_scan) as d:
            cov = ocr_engine._image_coverage_ratio(d[0])
            self.assertGreater(cov, 0.9)

        doc = pymupdf.open()
        p = doc.new_page()
        fake = [TextBlock(pymupdf.Rect(10, 10, 300, 100), "ÀÁÂÃ ÄÅÆÇ Ğǆƃ †‡‰Š ‹ŒŽ™ š›œŸ", 12, (0, 0, 0))]
        needed, _ = ocr_engine.detect_ocr_need(p, fake)
        self.assertTrue(needed)
        doc.close()


class TestPdfTools(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="bnpdf_t_tools_")
        self.tmp = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_merge_split_inplace_compress_images_text_and_searchable(self) -> None:
        p1 = _make_sample_pdf(str(self.tmp / "a.pdf"), pages=2)
        p2 = _make_sample_pdf(str(self.tmp / "b.pdf"), pages=1)
        merged = str(self.tmp / "merged.pdf")
        self.assertEqual(pdf_tools.merge_pdfs([p1, p2], merged), 3)

        self.assertEqual(pdf_tools.parse_page_ranges("1–2, end", 3), [0, 1, 2])
        with self.assertRaises(ValueError):
            pdf_tools.parse_page_ranges("1-9", 3)

        self.assertEqual(pdf_tools.extract_pages(merged, "1-2", merged), 2)
        before, after = pdf_tools.compress_pdf(merged, merged, mode="balanced")
        self.assertGreater(before, 0)
        self.assertGreater(after, 0)

        img_dir = str(self.tmp / "imgs")
        n_imgs = pdf_tools.pdf_to_images(merged, img_dir, page_spec="1", dpi=100, fmt="png")
        self.assertEqual(n_imgs, 1)
        img_files = list(Path(img_dir).glob("*.png"))
        rebuilt = str(self.tmp / "from_img.pdf")
        self.assertEqual(pdf_tools.images_to_pdf([str(f) for f in img_files], rebuilt, fit_a4=True), 1)

        doc = PdfDocument()
        doc.open(p1)
        doc.add_text(0, 50, 320, "আমার সোনার বাংলা এক্সপোর্ট টেস্ট।", 14, (0, 0, 0))
        txt_out = str(self.tmp / "out.txt")
        self.assertEqual(pdf_tools.export_text(doc, txt_out), 2)
        exported = Path(txt_out).read_text(encoding="utf-8")
        self.assertIn("আমার সোনার বাংলা এক্সপোর্ট টেস্ট", exported)
        self.assertIn("English paragraph on page 2", exported)
        doc.close()

        scan_pdf = _make_scanned_pdf(str(self.tmp / "scan.pdf"))
        searchable = str(self.tmp / "searchable.pdf")
        self.assertEqual(pdf_tools.bake_searchable_pdf(scan_pdf, searchable, dpi=180), 1)
        with pymupdf.open(searchable) as sd:
            self.assertIn("BanglaPDF", sd[0].get_text())


class TestTtsAndSettings(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="bnpdf_t_tts_")
        self.tmp = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_clean_pack_bytes_and_timeline_edge_cases(self) -> None:
        self.assertEqual(clean_for_speech("Sen &amp; Co.[12] 2025-\n2026 C#"), "Sen & Co. 2025- 2026 C#")
        self.assertEqual(clean_for_speech("See https://example.com/a/b. Next."), "See . Next.")
        self.assertEqual(clean_for_speech("Page 12 of 34"), "")
        self.assertEqual(len(EN_VOICES), 4)
        self.assertEqual(len(BN_VOICES), 4)

        long_bn = "বাংলাদেশের প্রকৃতি অপূর্ব সুন্দর এবং নদীমাতৃক। " * 60
        segs = pack_blocks_into_segments([(long_bn, (0, "r0"))], max_bytes=3000, fast_start=False)
        self.assertTrue(len(segs) >= 2)
        for s in segs:
            self.assertLessEqual(len(s.text.encode("utf-8")), 3000)

        # Monotonic timeline + underscore match + Turkish İ case-fold expansion (must NOT IndexError!)
        seg = SpeechSegment("İİİİİ first. alpha_beta second.", False, [(0, 12, "b0"), (13, 31, "b1")])
        tl = _build_timeline(seg, [(100, "İİİİİ first"), (50, "alpha_beta second")])
        self.assertEqual([t for _, t in tl], ["b0", "b1"])
        self.assertGreaterEqual(tl[1][0], tl[0][0])

        # Reader.set_voices with empty speak result must NOT leave active=False, _paused=True
        r = Reader()
        try:
            r.active = True
            r._paused = True
            r._source_items = [("Page 1 of 2", (0, None))]
            r.set_voices(bn_voice="bn-BD-PradeepNeural")
            self.assertFalse(r.active)
            self.assertFalse(r._paused)
        finally:
            r.close()

    def test_live_cache_and_atomic_mp3_export(self) -> None:
        segs = pack_blocks_into_segments([("স্বাগতম বাংলা পিডিএফ স্টুডিওতে।", (0, "r0"))])
        cache = self.tmp / "cache"
        cache.mkdir()
        r1 = _synthesize_segment(segs[0], ["bn-BD-NabanitaNeural", "bn-BD-PradeepNeural"], "+0%", cache)
        t0 = time.perf_counter()
        r2 = _synthesize_segment(segs[0], ["bn-BD-NabanitaNeural", "bn-BD-PradeepNeural"], "+0%", cache)
        dt_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(dt_ms, 50.0, f"Cache hit should be instant, got {dt_ms:.1f}ms")
        self.assertEqual(r1.audio_path, r2.audio_path)

        mp3_out = str(self.tmp / "book.mp3")
        n = export_items_to_mp3(
            [("Welcome to BanglaPDF Studio.", (0, None))],
            mp3_out,
            "bn-BD-NabanitaNeural",
            "en-IN-NeerjaExpressiveNeural",
        )
        self.assertEqual(n, 1)
        self.assertGreater(os.path.getsize(mp3_out), 4000)

    def test_settings_store_atomic_corrupt_and_invalid_utf8(self) -> None:
        cfg_path = self.tmp / "settings.json"
        s = SettingsStore(cfg_path)
        s.save_position(str(self.tmp / "x.pdf"), 4, 1.75)
        s2 = SettingsStore(cfg_path)
        self.assertEqual(s2.get_position(str(self.tmp / "x.pdf")), (4, 1.75))

        # Corrupt JSON
        cfg_path.write_text("{bad json", encoding="utf-8")
        s3 = SettingsStore(cfg_path)
        self.assertTrue(cfg_path.with_suffix(".json.corrupt").is_file())
        self.assertEqual(s3.data["volume"], 100)

        # Invalid UTF-8 binary corruption must NOT crash startup!
        cfg_path.write_bytes(b"\xff\xfe\x80\x00not-utf8")
        s_bin = SettingsStore(cfg_path)
        self.assertEqual(s_bin.data["volume"], 100)

        # Invalid field types & Infinity
        cfg_path.write_text(json.dumps({"positions": [], "volume": "loud", "recent_files": 123}), encoding="utf-8")
        s4 = SettingsStore(cfg_path)
        self.assertIsInstance(s4.data["positions"], dict)
        self.assertIsInstance(s4.data["recent_files"], list)
        self.assertEqual(s4.data["volume"], 100)


class TestMainWindowUI(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="bnpdf_t_ui_")
        self.tmp = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_multitab_themes_search_pan_slider_and_focus_safe_shortcuts(self) -> None:
        p1 = _make_sample_pdf(str(self.tmp / "one.pdf"), pages=2)
        p2 = _make_sample_pdf(str(self.tmp / "two.pdf"), pages=2)
        # Inject isolated temp SettingsStore so tests NEVER modify ~/.banglapdf_studio.json!
        isolated_cfg = SettingsStore(self.tmp / "isolated_settings.json")
        w = MainWindow(settings=isolated_cfg)
        try:
            self.assertFalse(w.act_save.isEnabled())
            self.assertFalse(w.btn_pause.isEnabled())

            w.load_pdf(p1)
            w.load_pdf(p2)
            self.assertEqual(w.tab_bar.count(), 2)
            self.assertTrue(w.act_save.isEnabled())

            # Search & focus-safe Space inside search_input
            w.show_search_bar()
            w.search_input.setFocus()
            w.search_input.setText("English")
            w._run_search()
            self.assertGreaterEqual(len(w._search_hits), 1)
            w.reader.active = True
            w.reader._paused = False
            ev_space = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " ")
            self.assertFalse(w.eventFilter(w.search_input, ev_space))
            self.assertFalse(w.reader._paused)
            w.reader.active = False

            # Middle-mouse press over PageView MUST propagate & activate pan!
            me = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(50, 50),
                QPointF(50, 50),
                Qt.MouseButton.MiddleButton,
                Qt.MouseButton.MiddleButton,
                Qt.KeyboardModifier.NoModifier,
            )
            QApplication.sendEvent(w.view, me)
            self.assertTrue(w._pan_active)
            me_rel = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(50, 50),
                QPointF(50, 50),
                Qt.MouseButton.MiddleButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            QApplication.sendEvent(w.view, me_rel)
            self.assertFalse(w._pan_active)

            # ClickableSlider supports track click + drag scrubbing
            slider = ClickableSlider(Qt.Orientation.Horizontal)
            slider.resize(200, 20)
            slider.setRange(0, 1000)
            clicks = []
            slider.clicked_value.connect(clicks.append)
            sm = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(100, 10),
                QPointF(100, 10),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            QApplication.sendEvent(slider, sm)
            self.assertTrue(len(clicks) == 1 and 400 <= clicks[0] <= 600)

            # Closing inactive tab 0 must NOT disrupt active tab 1's search hits!
            w.close_tab(0)
            self.assertEqual(w.tab_bar.count(), 1)
            self.assertGreaterEqual(len(w._search_hits), 1)

            for th in ("Warm Sepia", "Night Mode", "Original"):
                w._set_reading_theme(th)

            w.close_current_tab()
            self.assertEqual(w.stack.currentIndex(), 0)
            self.assertFalse(w.act_save.isEnabled())
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

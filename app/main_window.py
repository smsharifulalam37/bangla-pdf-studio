"""BanglaPDF Studio — Modern English PDF Reader, Editor, Auto-OCR & Voice Studio."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

import numpy as np
import pymupdf
from PySide6.QtCore import QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabBar,
    QTabWidget,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import ocr_engine, pdf_tools
from .pdf_engine import PdfDocument
from .settings_store import SettingsStore
from .theme import STUDIO_QSS
from .tts_engine import BN_VOICES, EN_VOICES, SPEED_MAP, Reader, export_items_to_mp3

EDITOR_FONT = "Nirmala UI"


class OcrWorker(QThread):
    """Runs Tesseract Bengali+English OCR on a single page in the background."""

    finished_ocr = Signal(str, int, list, str)  # pdf_path, page_no, blocks, reason
    failed_ocr = Signal(str, int, str)          # pdf_path, page_no, error

    def __init__(self, pdf_path: str, page_no: int, reason: str) -> None:
        super().__init__()
        self.pdf_path = pdf_path
        self.page_no = page_no
        self.reason = reason

    def run(self) -> None:
        try:
            with pymupdf.open(self.pdf_path) as doc:
                blocks = ocr_engine.ocr_page(doc[self.page_no])
            self.finished_ocr.emit(self.pdf_path, self.page_no, blocks, self.reason)
        except Exception as e:
            self.failed_ocr.emit(self.pdf_path, self.page_no, str(e))


@dataclass
class TabSession:
    """State for one open PDF tab."""

    pdf: PdfDocument
    page_no: int = 0
    zoom: float = 1.35
    render_cache: dict[tuple[int, int], QPixmap] = field(default_factory=dict)


class PageView(QWidget):
    clicked = Signal(float, float)                # PDF coordinates
    right_clicked = Signal(float, float, object)  # PDF x, y, global QPoint

    def __init__(self) -> None:
        super().__init__()
        self.pixmap: QPixmap | None = None
        self.zoom = 1.4
        self.highlight: pymupdf.Rect | None = None
        self.hover: pymupdf.Rect | None = None
        self.search_rects: list[pymupdf.Rect] = []
        self.active_search_rect: pymupdf.Rect | None = None
        self.setMouseTracking(True)
        self.hover_lookup = None

    def set_pixmap(self, pm: QPixmap, zoom: float) -> None:
        self.pixmap, self.zoom = pm, zoom
        self.setFixedSize(pm.size())
        self.update()

    def _qrect(self, r: pymupdf.Rect) -> QRectF:
        z = self.zoom
        return QRectF(r.x0 * z, r.y0 * z, r.width * z, r.height * z)

    def paintEvent(self, _) -> None:
        if not self.pixmap:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, self.pixmap)
        for sr in self.search_rects:
            p.fillRect(self._qrect(sr), QColor(249, 115, 22, 75))
        if self.active_search_rect is not None:
            p.fillRect(self._qrect(self.active_search_rect), QColor(249, 115, 22, 130))
            p.setPen(QPen(QColor(234, 88, 12), 2))
            p.drawRect(self._qrect(self.active_search_rect))
        if self.hover is not None:
            p.setPen(QPen(QColor(59, 130, 246), 1.5, Qt.PenStyle.DashLine))
            p.drawRect(self._qrect(self.hover))
        if self.highlight is not None:
            p.fillRect(self._qrect(self.highlight), QColor(250, 204, 21, 95))
            p.setPen(QPen(QColor(234, 179, 8), 1.5))
            p.drawRect(self._qrect(self.highlight))
        p.end()

    def mouseMoveEvent(self, e) -> None:
        if self.hover_lookup:
            r = self.hover_lookup(e.position().x() / self.zoom, e.position().y() / self.zoom)
            if r != self.hover:
                self.hover = r
                self.update()

    def mousePressEvent(self, e) -> None:
        x = e.position().x() / self.zoom
        y = e.position().y() / self.zoom
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(x, y)
        elif e.button() == Qt.MouseButton.RightButton:
            self.right_clicked.emit(x, y, e.globalPosition().toPoint())


class TextDialog(QDialog):
    """Bilingual Bengali + English text editor dialog."""

    def __init__(self, parent, title: str, text: str, size: float, color) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(580, 380)
        self.color = color

        self.edit = QPlainTextEdit(text)
        self.edit.setFont(QFont(EDITOR_FONT, 13))

        self.size = QDoubleSpinBox()
        self.size.setRange(4, 96)
        self.size.setValue(round(size, 1))

        self.color_btn = QPushButton("Choose Color")
        self.color_btn.clicked.connect(self._pick)
        self._paint_btn()

        form = QFormLayout()
        form.addRow("Font Size (pt):", self.size)
        form.addRow("Text Color:", self.color_btn)

        hint = QLabel("Tip: Supports both Unicode Bengali (Avro / Windows Bengali) and English.")
        hint.setObjectName("mutedLabel")

        bb = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.addWidget(self.edit)
        lay.addLayout(form)
        lay.addWidget(hint)
        lay.addWidget(bb)

    def _paint_btn(self) -> None:
        r, g, b = (int(c * 255) for c in self.color)
        fg = "white" if (r + g + b) < 380 else "black"
        self.color_btn.setStyleSheet(
            f"background: rgb({r},{g},{b}); color: {fg}; border-radius: 6px; padding: 5px 12px;"
        )

    def _pick(self) -> None:
        r, g, b = (int(c * 255) for c in self.color)
        c = QColorDialog.getColor(QColor(r, g, b), self)
        if c.isValid():
            self.color = (c.redF(), c.greenF(), c.blueF())
            self._paint_btn()

    def values(self):
        return self.edit.toPlainText(), self.size.value(), self.color


class MergeDialog(QDialog):
    """Select and reorder multiple PDFs to merge."""

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.setWindowTitle("Merge PDFs")
        self.resize(540, 380)
        self.files: list[str] = []

        self.list_widget = QListWidget()
        self.list_widget.setDragDropMode(QListWidget.DragDropMode.InternalMove)

        btn_add = QPushButton("+ Add PDFs")
        btn_add.setObjectName("primaryBtn")
        btn_add.clicked.connect(self._add_files)

        btn_remove = QPushButton("Remove Selected")
        btn_remove.clicked.connect(self._remove_selected)

        btn_up = QPushButton("Move Up")
        btn_up.clicked.connect(lambda: self._move(-1))

        btn_down = QPushButton("Move Down")
        btn_down.clicked.connect(lambda: self._move(1))

        controls = QHBoxLayout()
        controls.addWidget(btn_add)
        controls.addWidget(btn_remove)
        controls.addStretch()
        controls.addWidget(btn_up)
        controls.addWidget(btn_down)

        hint = QLabel("Drag items or use Move Up / Down to set the merge order.")
        hint.setObjectName("mutedLabel")

        bb = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Merge & Save...")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.addLayout(controls)
        lay.addWidget(self.list_widget)
        lay.addWidget(hint)
        lay.addWidget(bb)

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select PDF Files to Merge", "", "PDF Files (*.pdf)"
        )
        for p in paths:
            item = QListWidgetItem(f"{Path(p).name}   —   {p}")
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.list_widget.addItem(item)

    def _remove_selected(self) -> None:
        for item in self.list_widget.selectedItems():
            self.list_widget.takeItem(self.list_widget.row(item))

    def _move(self, delta: int) -> None:
        row = self.list_widget.currentRow()
        if row < 0:
            return
        new_row = row + delta
        if 0 <= new_row < self.list_widget.count():
            item = self.list_widget.takeItem(row)
            self.list_widget.insertItem(new_row, item)
            self.list_widget.setCurrentRow(new_row)

    def selected_paths(self) -> list[str]:
        return [
            self.list_widget.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.list_widget.count())
        ]


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("BanglaPDF Studio")
        self.resize(1300, 880)
        self.setStyleSheet(STUDIO_QSS)
        self.setAcceptDrops(True)

        self.settings = SettingsStore()
        self.sessions: list[TabSession] = []
        self._active_idx = -1
        self.pdf = PdfDocument()
        self.page_no = 0
        self.zoom = 1.35
        self.mode = "read"
        self.auto_ocr_enabled = bool(self.settings.data.get("auto_ocr", True))
        self.smart_skip_enabled = bool(self.settings.data.get("smart_skip", True))
        self.reading_theme = str(self.settings.data.get("reading_theme", "Original"))
        self._ocr_workers: dict[tuple[str, int], OcrWorker] = {}
        self._pending_read_after_ocr: tuple[str, int] | None = None
        self._render_cache: dict[tuple[int, int, str], QPixmap] = {}
        self._search_hits: list[tuple[int, pymupdf.Rect]] = []
        self._search_idx = -1
        self._seeking = False
        self._thumb_next = 0
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setInterval(15)
        self._thumb_timer.timeout.connect(self._render_thumb_batch)

        self.reader = Reader()
        self.reader.skip_urls = self.smart_skip_enabled
        self.reader.chunk_started.connect(self._on_chunk)
        self.reader.progress_changed.connect(self._on_audio_progress)
        self.reader.finished.connect(self._on_read_finished)
        self.reader.error.connect(lambda m: QMessageBox.warning(self, "Read Aloud", m))

        self._build_menus()
        self._build_toolbar()
        self._build_body()
        self._apply_saved_voice_settings()
        self.statusBar().showMessage("Ready — Open a PDF, drop a file here, or pick a recent document.")

    # ---------------- Menus & Toolbar ----------------
    def _act(self, text: str, slot, shortcut: str | None = None, checkable: bool = False) -> QAction:
        a = QAction(text, self)
        a.triggered.connect(slot)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        a.setCheckable(checkable)
        return a

    def _build_menus(self) -> None:
        mb = self.menuBar()

        # File
        m_file = mb.addMenu("&File")
        self.act_open = self._act("Open PDF...", self.open_file, "Ctrl+O")
        self.act_save = self._act("Save", self.save_file, "Ctrl+S")
        self.act_save_as = self._act("Save As...", self.save_as, "Ctrl+Shift+S")
        self.act_close_tab = self._act("Close Current PDF", self.close_current_tab, "Ctrl+W")
        self.act_close_all = self._act("Close All PDFs", self.close_all_tabs)
        self.act_undo = self._act("Undo", self.undo, "Ctrl+Z")
        m_file.addActions([self.act_open, self.act_save, self.act_save_as])
        m_file.addSeparator()
        m_file.addActions([self.act_close_tab, self.act_close_all])
        m_file.addSeparator()
        m_file.addAction(self.act_undo)
        m_file.addSeparator()
        m_file.addAction(self._act("Exit", self.close, "Ctrl+Q"))

        # Edit
        m_edit = mb.addMenu("&Edit")
        self.mode_actions = {
            "read": self._act("Read Mode", lambda: self.set_mode("read"), "Ctrl+1", True),
            "edit": self._act("Edit Text Mode", lambda: self.set_mode("edit"), "Ctrl+E", True),
            "add": self._act("Add Text Mode", lambda: self.set_mode("add"), "Ctrl+T", True),
        }
        self.mode_actions["read"].setChecked(True)
        m_edit.addActions(list(self.mode_actions.values()))
        m_edit.addSeparator()
        m_edit.addAction(self._act("Find in Document...", self.show_search_bar, "Ctrl+F"))
        m_edit.addSeparator()
        m_edit.addAction(self._act("Rotate Page 90° Right", lambda: self.rotate_current(90), "Ctrl+R"))
        m_edit.addAction(self._act("Delete Current Page", self.delete_current_page))

        # OCR
        m_ocr = mb.addMenu("&OCR")
        self.act_auto_ocr = self._act("Auto-OCR Scanned / Damaged Pages", self._toggle_auto_ocr, checkable=True)
        self.act_auto_ocr.setChecked(self.auto_ocr_enabled)
        self.act_ocr_page = self._act("Run Bengali + English OCR on Current Page", self.run_ocr_current_page, "Ctrl+Shift+O")
        self.act_ocr_doc = self._act("Run OCR on Entire Document...", self.run_ocr_all_pages)
        m_ocr.addActions([self.act_auto_ocr, self.act_ocr_page, self.act_ocr_doc])

        # Tools
        m_tools = mb.addMenu("&Tools")
        self.act_export_mp3 = self._act("Export Audio (MP3 Audiobook)...", self.tool_export_mp3)
        self.act_word_pdf = self._act("Word (.docx) to PDF...", self.tool_word_to_pdf)
        self.act_merge = self._act("Merge PDFs...", self.tool_merge_pdfs)
        self.act_split = self._act("Split / Extract Pages...", self.tool_extract_pages)
        self.act_img_pdf = self._act("Images to PDF...", self.tool_images_to_pdf)
        self.act_compress = self._act("Compress PDF...", self.tool_compress_pdf)
        m_tools.addAction(self.act_export_mp3)
        m_tools.addSeparator()
        m_tools.addActions([
            self.act_word_pdf,
            self.act_merge,
            self.act_split,
            self.act_img_pdf,
            self.act_compress,
        ])
        self.tools_menu = m_tools

        # Read Aloud
        m_read = mb.addMenu("&Read Aloud")
        m_read.addAction(self._act("Read Current Page", self.read_page, "F5"))
        m_read.addAction(self._act("Read From Current Page to End", self.read_from_here, "Shift+F5"))
        m_read.addSeparator()
        self.act_smart_skip = self._act(
            "Smart Skip Headers, Footers & URLs", self._toggle_smart_skip, checkable=True
        )
        self.act_smart_skip.setChecked(self.smart_skip_enabled)
        m_read.addAction(self.act_smart_skip)
        m_read.addSeparator()
        m_read.addAction(self._act("Previous Line", self.reader.skip_prev, "Alt+Left"))
        m_read.addAction(self._act("Next Line (Skip)", self.reader.skip_next, "Alt+Right"))
        m_read.addAction(self._act("Pause / Resume", self.reader.pause_resume, "Space"))
        m_read.addAction(self._act("Stop Reading", self.stop_reading, "Esc"))

    def _build_toolbar(self) -> None:
        tb = QToolBar("Main Toolbar")
        tb.setMovable(False)
        tb.setIconSize(QSize(18, 18))
        self.addToolBar(tb)

        self.act_sidebar = self._act("Pages", self._toggle_sidebar, checkable=True)
        self.act_sidebar.setChecked(True)
        tb.addAction(self.act_sidebar)
        tb.addSeparator()

        tb.addAction(self.act_open)
        tb.addAction(self.act_save)
        tb.addAction(self.act_undo)
        tb.addSeparator()

        tb.addAction(self._act("Prev", lambda: self.goto(self.page_no - 1), "PgUp"))
        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setFixedWidth(60)
        self.page_spin.valueChanged.connect(lambda v: self.goto(v - 1))
        tb.addWidget(self.page_spin)
        self.page_lbl = QLabel(" / 0  ")
        self.page_lbl.setObjectName("mutedLabel")
        tb.addWidget(self.page_lbl)
        tb.addAction(self._act("Next", lambda: self.goto(self.page_no + 1), "PgDown"))
        tb.addSeparator()

        tb.addAction(self._act("−", lambda: self.set_zoom(self.zoom / 1.2), "Ctrl+-"))
        self.zoom_lbl = QLabel(" 135% ")
        self.zoom_lbl.setObjectName("mutedLabel")
        tb.addWidget(self.zoom_lbl)
        tb.addAction(self._act("+", lambda: self.set_zoom(self.zoom * 1.2), "Ctrl+="))
        tb.addAction(self._act("Fit", self.fit_width, "Ctrl+0"))
        tb.addSeparator()

        tb.addAction(self.mode_actions["read"])
        tb.addAction(self.mode_actions["edit"])
        tb.addAction(self.mode_actions["add"])
        tb.addSeparator()

        tb.addAction(self.act_ocr_page)
        tb.addAction(self._act("Find", self.show_search_bar))

        self.theme_combo = QComboBox()
        self.theme_combo.addItems(["Original", "Warm Sepia", "Night Mode"])
        self.theme_combo.setCurrentText(self.reading_theme)
        self.theme_combo.setToolTip("Eye-comfort reading theme")
        self.theme_combo.currentTextChanged.connect(self._set_reading_theme)
        tb.addWidget(self.theme_combo)

        tools_btn = QToolButton()
        tools_btn.setText("Tools ▾")
        tools_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        tools_btn.setMenu(self.tools_menu)
        tb.addWidget(tools_btn)

    def _build_body(self) -> None:
        root = QWidget()
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # Stacked main area: index 0 = Welcome screen, index 1 = Document workspace
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_welcome())
        self.stack.addWidget(self._build_workspace())
        root_lay.addWidget(self.stack, stretch=1)

        # Bottom Read-Aloud Studio Bar
        root_lay.addWidget(self._build_audio_bar())
        self.setCentralWidget(root)

    def _build_welcome(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame()
        card.setObjectName("welcomeCard")
        card.setFixedWidth(560)
        clay = QVBoxLayout(card)
        clay.setContentsMargins(36, 36, 36, 36)
        clay.setSpacing(14)

        title = QLabel("BanglaPDF Studio")
        title.setObjectName("welcomeTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        sub = QLabel(
            "Read, edit, and listen to Bengali & English PDFs with automatic OCR "
            "and built-in conversion tools."
        )
        sub.setObjectName("welcomeSub")
        sub.setWordWrap(True)
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)

        open_btn = QPushButton("Open PDF Document")
        open_btn.setObjectName("primaryBtn")
        open_btn.setFixedHeight(42)
        open_btn.clicked.connect(self.open_file)

        grid = QGridLayout()
        grid.setSpacing(10)
        quick = [
            ("Word to PDF", self.tool_word_to_pdf),
            ("Merge PDFs", self.tool_merge_pdfs),
            ("Images to PDF", self.tool_images_to_pdf),
            ("Compress PDF", self.tool_compress_pdf),
        ]
        for idx, (label, fn) in enumerate(quick):
            b = QPushButton(label)
            b.setFixedHeight(38)
            b.clicked.connect(fn)
            grid.addWidget(b, idx // 2, idx % 2)

        ocr_status = (
            "Auto-OCR Ready (Tesseract Bengali + English)"
            if ocr_engine.is_ocr_available()
            else "Tesseract OCR not detected yet"
        )
        pill = QLabel(ocr_status)
        pill.setObjectName("badgePill")
        pill.setAlignment(Qt.AlignmentFlag.AlignCenter)

        clay.addWidget(title)
        clay.addWidget(sub)
        clay.addSpacing(8)
        clay.addWidget(open_btn)
        clay.addLayout(grid)

        rec_lbl = QLabel("Recent Documents")
        rec_lbl.setObjectName("mutedLabel")
        self.recent_list = QListWidget()
        self.recent_list.setObjectName("recentList")
        self.recent_list.setMaximumHeight(130)
        self.recent_list.itemActivated.connect(
            lambda item: self.load_pdf(item.data(Qt.ItemDataRole.UserRole))
        )
        self.recent_list.itemClicked.connect(
            lambda item: self.load_pdf(item.data(Qt.ItemDataRole.UserRole))
        )
        clay.addSpacing(4)
        clay.addWidget(rec_lbl)
        clay.addWidget(self.recent_list)
        self._refresh_recent_list()

        clay.addSpacing(4)
        clay.addWidget(pill, alignment=Qt.AlignmentFlag.AlignCenter)

        outer.addWidget(card)
        return page

    def _refresh_recent_list(self) -> None:
        self.recent_list.clear()
        files = self.settings.recent_files()
        if not files:
            item = QListWidgetItem("No recent PDFs yet — click Open PDF Document above.")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.recent_list.addItem(item)
            return
        for p in files[:6]:
            pg, _ = self.settings.get_position(p)
            item = QListWidgetItem(f"📄  {Path(p).name}   (Page {pg + 1})")
            item.setToolTip(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.recent_list.addItem(item)

    def _build_workspace(self) -> QWidget:
        wrapper = QWidget()
        wlay = QVBoxLayout(wrapper)
        wlay.setContentsMargins(0, 0, 0, 0)
        wlay.setSpacing(0)

        # Multi-PDF Tab Strip
        tab_strip = QFrame()
        tab_strip.setObjectName("tabStrip")
        tlay = QHBoxLayout(tab_strip)
        tlay.setContentsMargins(8, 0, 8, 0)
        tlay.setSpacing(6)

        self.tab_bar = QTabBar()
        self.tab_bar.setObjectName("docTabs")
        self.tab_bar.setTabsClosable(True)
        self.tab_bar.setMovable(True)
        self.tab_bar.setExpanding(False)
        self.tab_bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tab_bar.currentChanged.connect(self._on_tab_changed)
        self.tab_bar.tabCloseRequested.connect(self.close_tab)
        self.tab_bar.tabMoved.connect(self._on_tab_moved)

        btn_new_tab = QPushButton("+ Open PDF")
        btn_new_tab.setToolTip("Open another PDF in a new tab (Ctrl+O)")
        btn_new_tab.setFixedHeight(28)
        btn_new_tab.clicked.connect(self.open_file)

        tlay.addWidget(self.tab_bar, stretch=1)
        tlay.addWidget(btn_new_tab)
        wlay.addWidget(tab_strip)

        # Collapsible Ctrl+F Search Bar
        self.search_bar = QFrame()
        self.search_bar.setObjectName("searchBar")
        self.search_bar.setVisible(False)
        slay = QHBoxLayout(self.search_bar)
        slay.setContentsMargins(12, 6, 12, 6)
        slay.setSpacing(8)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Find Bengali or English text across document...")
        self.search_input.returnPressed.connect(self._run_search)
        self.search_count_lbl = QLabel("")
        self.search_count_lbl.setObjectName("mutedLabel")
        btn_s_prev = QPushButton("Prev")
        btn_s_prev.clicked.connect(lambda: self._step_search(-1))
        btn_s_next = QPushButton("Next")
        btn_s_next.clicked.connect(lambda: self._step_search(1))
        btn_s_close = QPushButton("✕")
        btn_s_close.setFixedWidth(30)
        btn_s_close.clicked.connect(self._hide_search_bar)
        slay.addWidget(QLabel("Find:"))
        slay.addWidget(self.search_input, stretch=1)
        slay.addWidget(self.search_count_lbl)
        slay.addWidget(btn_s_prev)
        slay.addWidget(btn_s_next)
        slay.addWidget(btn_s_close)
        wlay.addWidget(self.search_bar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left Tabbed Sidebar: Pages (Thumbnails) | Outline (Bookmarks)
        self.sidebar = QTabWidget()
        self.sidebar.setObjectName("sideTabs")
        self.sidebar.setMinimumWidth(165)
        self.sidebar.setMaximumWidth(260)

        self.thumbs = QListWidget()
        self.thumbs.setObjectName("thumbList")
        self.thumbs.setViewMode(QListWidget.ViewMode.IconMode)
        self.thumbs.setIconSize(QSize(116, 155))
        self.thumbs.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.thumbs.setMovement(QListWidget.Movement.Static)
        self.thumbs.setSpacing(6)
        self.thumbs.currentRowChanged.connect(self._on_thumb_selected)
        self.thumbs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.thumbs.customContextMenuRequested.connect(self._thumb_context_menu)

        self.outline_tree = QTreeWidget()
        self.outline_tree.setObjectName("outlineTree")
        self.outline_tree.setHeaderHidden(True)
        self.outline_tree.itemClicked.connect(self._on_outline_clicked)

        self.sidebar.addTab(self.thumbs, "Pages")
        self.sidebar.addTab(self.outline_tree, "Outline")

        # Center Document Canvas
        self.view = PageView()
        self.view.clicked.connect(self._on_click)
        self.view.right_clicked.connect(self._on_right_click)
        self.view.hover_lookup = self._hover_rect

        self.scroll = QScrollArea()
        self.scroll.setWidget(self.view)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.splitter.addWidget(self.sidebar)
        self.splitter.addWidget(self.scroll)
        self.splitter.setSizes([185, 1115])
        wlay.addWidget(self.splitter, stretch=1)
        return wrapper

    def _build_audio_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("audioBar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(14, 6, 14, 8)
        outer.setSpacing(6)

        # Row 1: Scrubber + Elapsed / Total Time + Volume
        prog_row = QHBoxLayout()
        prog_row.setSpacing(10)
        self.time_elapsed_lbl = QLabel("0:00")
        self.time_elapsed_lbl.setObjectName("mutedLabel")
        self.audio_slider = QSlider(Qt.Orientation.Horizontal)
        self.audio_slider.setRange(0, 0)
        self.audio_slider.sliderPressed.connect(lambda: setattr(self, "_seeking", True))
        self.audio_slider.sliderReleased.connect(self._on_slider_released)
        self.time_total_lbl = QLabel("0:00")
        self.time_total_lbl.setObjectName("mutedLabel")

        vol_lbl = QLabel("Vol:")
        vol_lbl.setObjectName("mutedLabel")
        self.vol_slider = QSlider(Qt.Orientation.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(100)
        self.vol_slider.setFixedWidth(72)
        self.vol_slider.valueChanged.connect(self.reader.set_volume)

        prog_row.addWidget(self.time_elapsed_lbl)
        prog_row.addWidget(self.audio_slider, stretch=1)
        prog_row.addWidget(self.time_total_lbl)
        prog_row.addSpacing(10)
        prog_row.addWidget(vol_lbl)
        prog_row.addWidget(self.vol_slider)
        outer.addLayout(prog_row)

        # Row 2: Transport + Voices + Speed + Status Badge
        lay = QHBoxLayout()
        lay.setSpacing(8)

        self.btn_read_page = QPushButton("▶  Read Page")
        self.btn_read_page.setObjectName("primaryBtn")
        self.btn_read_page.clicked.connect(self.read_page)

        self.btn_read_all = QPushButton("Read All")
        self.btn_read_all.clicked.connect(self.read_from_here)

        self.btn_prev = QPushButton("⏮ Prev")
        self.btn_prev.setToolTip("Jump back one line (Alt+Left)")
        self.btn_prev.clicked.connect(self.reader.skip_prev)

        self.btn_pause = QPushButton("⏯ Pause")
        self.btn_pause.setToolTip("Pause / Resume (Space)")
        self.btn_pause.clicked.connect(self.reader.pause_resume)

        self.btn_next = QPushButton("⏭ Next")
        self.btn_next.setToolTip("Skip current line and jump to next (Alt+Right)")
        self.btn_next.clicked.connect(self.reader.skip_next)

        self.btn_stop = QPushButton("⏹ Stop")
        self.btn_stop.setToolTip("Stop reading (Esc)")
        self.btn_stop.clicked.connect(self.stop_reading)

        lbl_bn = QLabel("Bengali:")
        lbl_bn.setObjectName("mutedLabel")
        self.bn_combo = QComboBox()
        self.bn_combo.addItems(BN_VOICES)
        self.bn_combo.currentTextChanged.connect(self._on_bn_voice_changed)

        lbl_en = QLabel("English:")
        lbl_en.setObjectName("mutedLabel")
        self.en_combo = QComboBox()
        self.en_combo.addItems(EN_VOICES)
        self.en_combo.currentTextChanged.connect(self._on_en_voice_changed)

        lbl_spd = QLabel("Speed:")
        lbl_spd.setObjectName("mutedLabel")
        self.rate_combo = QComboBox()
        self.rate_combo.addItems(SPEED_MAP)
        self.rate_combo.setCurrentText("1.0x")
        self.rate_combo.currentTextChanged.connect(self._on_speed_changed)

        self.voice_badge = QLabel("Idle")
        self.voice_badge.setObjectName("badgePill")

        lay.addWidget(self.btn_read_page)
        lay.addWidget(self.btn_read_all)
        lay.addWidget(self.btn_prev)
        lay.addWidget(self.btn_pause)
        lay.addWidget(self.btn_next)
        lay.addWidget(self.btn_stop)
        lay.addSpacing(6)
        lay.addWidget(lbl_bn)
        lay.addWidget(self.bn_combo)
        lay.addWidget(lbl_en)
        lay.addWidget(self.en_combo)
        lay.addWidget(lbl_spd)
        lay.addWidget(self.rate_combo)
        lay.addStretch()
        lay.addWidget(self.voice_badge)
        outer.addLayout(lay)
        return bar

    def _apply_saved_voice_settings(self) -> None:
        bn = self.settings.data.get("bn_voice")
        if bn in BN_VOICES:
            self.bn_combo.setCurrentText(bn)
        en = self.settings.data.get("en_voice")
        if en in EN_VOICES:
            self.en_combo.setCurrentText(en)
        spd = self.settings.data.get("speed")
        if spd in SPEED_MAP:
            self.rate_combo.setCurrentText(spd)

    def _on_bn_voice_changed(self, text: str) -> None:
        if text in BN_VOICES:
            self.reader.bn_voice = BN_VOICES[text]
            self.settings.data["bn_voice"] = text
            self.settings.save()

    def _on_en_voice_changed(self, text: str) -> None:
        if text in EN_VOICES:
            self.reader.en_voice = EN_VOICES[text]
            self.settings.data["en_voice"] = text
            self.settings.save()

    def _on_speed_changed(self, text: str) -> None:
        if text in SPEED_MAP:
            self.reader.rate = SPEED_MAP[text]
            self.settings.data["speed"] = text
            self.settings.save()

    @staticmethod
    def _fmt_ms(ms: int) -> str:
        s = max(0, ms // 1000)
        return f"{s // 60}:{s % 60:02d}"

    def _on_audio_progress(self, pos_ms: int, dur_ms: int) -> None:
        if dur_ms > 0:
            self.audio_slider.setRange(0, dur_ms)
            if not self._seeking:
                self.audio_slider.setValue(pos_ms)
            self.time_elapsed_lbl.setText(self._fmt_ms(pos_ms))
            self.time_total_lbl.setText(self._fmt_ms(dur_ms))
        else:
            self.audio_slider.setRange(0, 0)
            self.time_elapsed_lbl.setText("0:00")
            self.time_total_lbl.setText("0:00")

    def _on_slider_released(self) -> None:
        self._seeking = False
        self.reader.seek_ms(self.audio_slider.value())

    # ---------------- File & Multi-Tab Operations ----------------
    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            if any(u.toLocalFile().lower().endswith(".pdf") for u in e.mimeData().urls()):
                e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        for u in e.mimeData().urls():
            p = u.toLocalFile()
            if p.lower().endswith(".pdf"):
                self.load_pdf(p)

    def _save_active_session_state(self) -> None:
        if 0 <= self._active_idx < len(self.sessions):
            sess = self.sessions[self._active_idx]
            sess.page_no = self.page_no
            sess.zoom = self.zoom
            sess.render_cache = self._render_cache
            if sess.pdf.path:
                self.settings.save_position(sess.pdf.path, self.page_no, self.zoom)

    def _activate_tab(self, idx: int) -> None:
        if not (0 <= idx < len(self.sessions)):
            self._active_idx = -1
            self.pdf = PdfDocument()
            self.page_no = 0
            self._render_cache = {}
            self.view.pixmap = None
            self.view.highlight = self.view.hover = None
            self.view.search_rects = []
            self.view.active_search_rect = None
            self._thumb_timer.stop()
            self.thumbs.clear()
            self.outline_tree.clear()
            self.page_lbl.setText(" / 0  ")
            self._refresh_recent_list()
            self.stack.setCurrentIndex(0)
            self._title()
            return

        self._active_idx = idx
        sess = self.sessions[idx]
        self.pdf = sess.pdf
        self.page_no = sess.page_no
        self.zoom = sess.zoom
        self._render_cache = sess.render_cache
        self.stack.setCurrentIndex(1)

        self.page_spin.blockSignals(True)
        self.page_spin.setMaximum(max(self.pdf.page_count, 1))
        self.page_spin.setValue(self.page_no + 1)
        self.page_spin.blockSignals(False)
        self.page_lbl.setText(f" / {self.pdf.page_count}  ")

        self.view.highlight = self.view.hover = None
        self._search_hits = []
        self._search_idx = -1
        self._sync_search_highlights()
        self._populate_thumbnails()
        self._populate_outline()
        self.render()
        self._title()
        self._maybe_auto_ocr(self.page_no)

    def _on_tab_changed(self, idx: int) -> None:
        if idx == self._active_idx:
            return
        self._save_active_session_state()
        self.stop_reading()
        self._activate_tab(idx)

    def _on_tab_moved(self, from_idx: int, to_idx: int) -> None:
        sess = self.sessions.pop(from_idx)
        self.sessions.insert(to_idx, sess)
        self._active_idx = self.tab_bar.currentIndex()

    def open_file(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open PDF(s)", "", "PDF Files (*.pdf)"
        )
        for path in paths:
            self.load_pdf(path)

    def load_pdf(self, path: str) -> None:
        norm = os.path.normcase(os.path.abspath(path))
        # If this PDF is already open in a tab, switch straight to it
        for i, sess in enumerate(self.sessions):
            if sess.pdf.path and os.path.normcase(os.path.abspath(sess.pdf.path)) == norm:
                self.tab_bar.setCurrentIndex(i)
                return

        doc = PdfDocument()
        try:
            doc.open(path)
        except Exception as e:
            QMessageBox.critical(self, "Open Failed", f"Could not open file:\n{e}")
            return

        self._save_active_session_state()
        self.stop_reading()
        last_page, last_zoom = self.settings.get_position(path)
        last_page = max(0, min(last_page, max(doc.page_count - 1, 0)))
        self.settings.record_open(path)
        sess = TabSession(pdf=doc, page_no=last_page, zoom=last_zoom)
        self.sessions.append(sess)
        idx = len(self.sessions) - 1

        self.tab_bar.blockSignals(True)
        self.tab_bar.addTab(Path(path).name)
        self.tab_bar.setTabToolTip(idx, path)
        self.tab_bar.setCurrentIndex(idx)
        self.tab_bar.blockSignals(False)
        self._activate_tab(idx)

    def close_current_tab(self) -> None:
        if self._active_idx >= 0:
            self.close_tab(self._active_idx)

    def close_tab(self, idx: int) -> bool:
        if not (0 <= idx < len(self.sessions)):
            return True
        sess = self.sessions[idx]
        if sess.pdf.modified:
            name = Path(sess.pdf.path).name if sess.pdf.path else "Untitled"
            r = QMessageBox.question(
                self,
                "Unsaved Changes",
                f"'{name}' has unsaved edits. Close this PDF without saving?",
            )
            if r != QMessageBox.StandardButton.Yes:
                return False

        if idx == self._active_idx:
            self._save_active_session_state()
            self.stop_reading()
        if sess.pdf.doc:
            sess.pdf.doc.close()
        self.sessions.pop(idx)

        self.tab_bar.blockSignals(True)
        self.tab_bar.removeTab(idx)
        new_idx = self.tab_bar.currentIndex() if self.sessions else -1
        self.tab_bar.blockSignals(False)
        self._activate_tab(new_idx)
        self.statusBar().showMessage("Closed PDF tab.", 2500)
        return True

    def close_all_tabs(self) -> None:
        while self.sessions:
            if not self.close_tab(len(self.sessions) - 1):
                break

    def save_file(self) -> None:
        if self.pdf.doc and self.pdf.path:
            try:
                self.pdf.save(self.pdf.path)
                self._title()
                self.statusBar().showMessage("Saved successfully.", 3000)
            except Exception:
                self.save_as()

    def save_as(self) -> None:
        if not self.pdf.doc:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save PDF As", self.pdf.path or "", "PDF Files (*.pdf)"
        )
        if path:
            self.pdf.save(path)
            self._title()
            self.statusBar().showMessage(f"Saved to {Path(path).name}", 3000)

    def undo(self) -> None:
        if self.pdf.doc and self.pdf.undo():
            self._render_cache.clear()
            self._populate_thumbnails()
            self.page_no = min(self.page_no, self.pdf.page_count - 1)
            self.render()
            self._title()

    def _title(self) -> None:
        name = Path(self.pdf.path).name if self.pdf.path else ""
        mark = "• " if self.pdf.modified else ""
        if 0 <= self._active_idx < self.tab_bar.count() and name:
            self.tab_bar.setTabText(self._active_idx, f"{mark}{name}")
        self.setWindowTitle(f"{mark}{name} — BanglaPDF Studio" if name else "BanglaPDF Studio")

    def _confirm_discard_all(self) -> bool:
        dirty = [
            Path(s.pdf.path).name if s.pdf.path else "Untitled"
            for s in self.sessions
            if s.pdf.modified
        ]
        if not dirty:
            return True
        r = QMessageBox.question(
            self,
            "Unsaved Changes",
            "The following open PDF(s) have unsaved edits:\n• "
            + "\n• ".join(dirty)
            + "\n\nExit without saving?",
        )
        return r == QMessageBox.StandardButton.Yes

    def closeEvent(self, e) -> None:
        if self._confirm_discard_all():
            self._save_active_session_state()
            self.reader.stop()
            for s in self.sessions:
                if s.pdf.doc:
                    s.pdf.doc.close()
            e.accept()
        else:
            e.ignore()

    # ---------------- Thumbnails, Outline, Search & Reading Themes ----------------
    def _toggle_sidebar(self) -> None:
        self.sidebar.setVisible(self.act_sidebar.isChecked())

    def _populate_outline(self) -> None:
        self.outline_tree.clear()
        toc = self.pdf.get_toc()
        if not toc:
            empty = QTreeWidgetItem(["No bookmarks / outline in this PDF"])
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.outline_tree.addTopLevelItem(empty)
            return
        stack: list[tuple[int, QTreeWidgetItem]] = []
        for level, title, page_1based in toc:
            item = QTreeWidgetItem([f"{title}  (p. {page_1based})"])
            item.setData(0, Qt.ItemDataRole.UserRole, max(0, page_1based - 1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            if stack:
                stack[-1][1].addChild(item)
            else:
                self.outline_tree.addTopLevelItem(item)
            stack.append((level, item))
        self.outline_tree.expandToDepth(1)

    def _on_outline_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        pno = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(pno, int):
            self.goto(pno)

    def show_search_bar(self) -> None:
        if not self.pdf.doc:
            return
        self.search_bar.setVisible(True)
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _hide_search_bar(self) -> None:
        self.search_bar.setVisible(False)
        self._search_hits = []
        self._search_idx = -1
        self.search_count_lbl.setText("")
        self._sync_search_highlights()

    def _run_search(self) -> None:
        q = self.search_input.text().strip()
        if not q or not self.pdf.doc:
            self._search_hits = []
            self._search_idx = -1
            self.search_count_lbl.setText("")
            self._sync_search_highlights()
            return
        self._search_hits = self.pdf.search_text(q)
        if not self._search_hits:
            self._search_idx = -1
            self.search_count_lbl.setText("0 matches")
            self._sync_search_highlights()
            return
        self._search_idx = 0
        self._jump_to_search_hit()

    def _step_search(self, delta: int) -> None:
        if not self._search_hits:
            self._run_search()
            return
        self._search_idx = (self._search_idx + delta) % len(self._search_hits)
        self._jump_to_search_hit()

    def _jump_to_search_hit(self) -> None:
        pno, rect = self._search_hits[self._search_idx]
        self.search_count_lbl.setText(f"{self._search_idx + 1} / {len(self._search_hits)}")
        if pno != self.page_no:
            self.goto(pno)
        self._sync_search_highlights()
        z = self.zoom
        self.scroll.ensureVisible(int(rect.x0 * z), int(rect.y1 * z), 60, 140)

    def _sync_search_highlights(self) -> None:
        self.view.search_rects = [r for p, r in self._search_hits if p == self.page_no]
        if 0 <= self._search_idx < len(self._search_hits):
            p, r = self._search_hits[self._search_idx]
            self.view.active_search_rect = r if p == self.page_no else None
        else:
            self.view.active_search_rect = None
        self.view.update()

    def _set_reading_theme(self, theme: str) -> None:
        self.reading_theme = theme
        self.settings.data["reading_theme"] = theme
        self.settings.save()
        self.render()

    @staticmethod
    def _apply_theme_filter(img: QImage, theme: str) -> QImage:
        if theme == "Original":
            return img
        rgb = img.convertToFormat(QImage.Format.Format_RGB888)
        w, h, bpl = rgb.width(), rgb.height(), rgb.bytesPerLine()
        buf = rgb.bits()
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, bpl))
        pix = arr[:, : w * 3].reshape((h, w, 3)).astype(np.float32)
        if theme == "Warm Sepia":
            pix[:, :, 0] *= 0.97
            pix[:, :, 1] *= 0.93
            pix[:, :, 2] *= 0.82
        elif theme == "Night Mode":
            # Soft high-contrast inversion (dark charcoal paper, warm off-white text)
            pix = 255.0 - pix
            pix = pix * 0.86 + 18.0
        out = np.clip(pix, 0, 255).astype(np.uint8)
        res = QImage(out.data, w, h, w * 3, QImage.Format.Format_RGB888)
        return res.copy()

    def _populate_thumbnails(self) -> None:
        self._thumb_timer.stop()
        self.thumbs.blockSignals(True)
        self.thumbs.clear()
        if self.pdf.doc:
            # Instant placeholder items; actual thumbnails render lazily in small batches
            for i in range(self.pdf.page_count):
                item = QListWidgetItem(f"Page {i + 1}")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.thumbs.addItem(item)
            if self.pdf.page_count > 0:
                self.thumbs.setCurrentRow(min(self.page_no, self.pdf.page_count - 1))
            self._thumb_next = 0
            self._thumb_timer.start()
        self.thumbs.blockSignals(False)

    def _render_thumb_batch(self) -> None:
        if not self.pdf.doc or self._thumb_next >= self.pdf.page_count:
            self._thumb_timer.stop()
            return
        end = min(self._thumb_next + 4, self.pdf.page_count)
        for i in range(self._thumb_next, end):
            pix = self.pdf.render_thumbnail(i, max_width=112)
            img = QImage(
                pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
            ).copy()
            item = self.thumbs.item(i)
            if item is not None:
                item.setIcon(QIcon(QPixmap.fromImage(img)))
        self._thumb_next = end
        if self._thumb_next >= self.pdf.page_count:
            self._thumb_timer.stop()

    def _on_thumb_selected(self, row: int) -> None:
        if row >= 0:
            self.goto(row)

    def _thumb_context_menu(self, pos) -> None:
        item = self.thumbs.itemAt(pos)
        if not item or not self.pdf.doc:
            return
        row = self.thumbs.row(item)
        menu = QMenu(self)
        menu.addAction("Rotate 90° Right", lambda: self._rotate_page(row, 90))
        menu.addAction("Rotate 90° Left", lambda: self._rotate_page(row, -90))
        menu.addAction("Run OCR on This Page", lambda: self._start_ocr(row, "Manual OCR", force=True))
        menu.addSeparator()
        menu.addAction("Delete Page", lambda: self._delete_page(row))
        menu.exec(self.thumbs.mapToGlobal(pos))

    def _rotate_page(self, page_no: int, delta: int) -> None:
        self.pdf.rotate_page(page_no, delta)
        self._render_cache.clear()
        self._populate_thumbnails()
        self.render()
        self._title()

    def rotate_current(self, delta: int = 90) -> None:
        if self.pdf.doc:
            self._rotate_page(self.page_no, delta)

    def _delete_page(self, page_no: int) -> None:
        try:
            self.pdf.delete_page(page_no)
        except Exception as e:
            QMessageBox.warning(self, "Cannot Delete Page", str(e))
            return
        self.page_no = min(self.page_no, self.pdf.page_count - 1)
        self.page_spin.blockSignals(True)
        self.page_spin.setMaximum(self.pdf.page_count)
        self.page_spin.setValue(self.page_no + 1)
        self.page_spin.blockSignals(False)
        self.page_lbl.setText(f" / {self.pdf.page_count}  ")
        self._populate_thumbnails()
        self.render()
        self._title()

    def delete_current_page(self) -> None:
        if self.pdf.doc:
            self._delete_page(self.page_no)

    def render(self) -> None:
        if not self.pdf.doc:
            return
        key = (self.page_no, int(round(self.zoom * 100)), self.reading_theme)
        pm = self._render_cache.get(key)
        if pm is None:
            pix = self.pdf.render(self.page_no, self.zoom)
            img = QImage(
                pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
            ).copy()
            img = self._apply_theme_filter(img, self.reading_theme)
            pm = QPixmap.fromImage(img)
            if len(self._render_cache) >= 8:
                self._render_cache.pop(next(iter(self._render_cache)))
            self._render_cache[key] = pm
        self.view.set_pixmap(pm, self.zoom)
        self.zoom_lbl.setText(f" {key[1]}% ")
        self._sync_search_highlights()

    def goto(self, n: int) -> None:
        if not self.pdf.doc or not (0 <= n < self.pdf.page_count):
            return
        if n == self.page_no and self.view.pixmap:
            return
        self.page_no = n
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(n + 1)
        self.page_spin.blockSignals(False)
        self.thumbs.blockSignals(True)
        self.thumbs.setCurrentRow(n)
        self.thumbs.blockSignals(False)
        self.view.highlight = self.view.hover = None
        self.render()
        self._maybe_auto_ocr(n)

    def set_zoom(self, z: float) -> None:
        self.zoom = max(0.5, min(z, 4.5))
        self.render()

    def fit_width(self) -> None:
        if not self.pdf.doc:
            return
        avail = max(self.scroll.viewport().width() - 48, 300)
        page_w = self.pdf.doc[self.page_no].rect.width
        self.set_zoom(avail / max(page_w, 1))

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        for m, a in self.mode_actions.items():
            a.setChecked(m == mode)
        self.view.setCursor(
            Qt.CursorShape.IBeamCursor if mode != "read" else Qt.CursorShape.ArrowCursor
        )
        tips = {
            "read": "Read Mode — click any paragraph to start reading aloud from there.",
            "edit": "Edit Text Mode — click any paragraph (including OCR-detected text) to edit.",
            "add": "Add Text Mode — click anywhere on the page to place new Bengali or English text.",
        }
        self.statusBar().showMessage(tips[mode])

    def _hover_rect(self, x: float, y: float):
        if not self.pdf.doc or self.mode == "add":
            return None
        b = self.pdf.block_at(self.page_no, x, y)
        return b.rect if b else None

    def _set_highlight(self, r) -> None:
        self.view.highlight = r
        self.view.update()

    # ---------------- Automatic & Manual OCR ----------------
    def _toggle_auto_ocr(self) -> None:
        self.auto_ocr_enabled = self.act_auto_ocr.isChecked()
        self.settings.data["auto_ocr"] = self.auto_ocr_enabled
        self.settings.save()
        state = "enabled" if self.auto_ocr_enabled else "disabled"
        self.statusBar().showMessage(f"Auto-OCR {state}.", 3000)

    def _toggle_smart_skip(self) -> None:
        self.smart_skip_enabled = self.act_smart_skip.isChecked()
        self.reader.skip_urls = self.smart_skip_enabled
        self.settings.data["smart_skip"] = self.smart_skip_enabled
        self.settings.save()
        state = "enabled" if self.smart_skip_enabled else "disabled"
        self.statusBar().showMessage(f"Smart Skip (headers, footers & URLs) {state}.", 3000)

    def _maybe_auto_ocr(self, page_no: int) -> None:
        if not self.auto_ocr_enabled or not self.pdf.doc or self.pdf.has_ocr(page_no):
            return
        if not ocr_engine.is_ocr_available():
            return
        page = self.pdf.doc[page_no]
        raw = self.pdf.raw_blocks(page_no)
        needed, reason = ocr_engine.detect_ocr_need(page, raw)
        if needed:
            self._start_ocr(page_no, reason, force=False)

    def run_ocr_current_page(self) -> None:
        if not self.pdf.doc:
            return
        self._start_ocr(self.page_no, "Manual OCR", force=True)

    def _start_ocr(self, page_no: int, reason: str, force: bool = False) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        if not ocr_engine.is_ocr_available():
            QMessageBox.warning(
                self,
                "Tesseract OCR Not Found",
                "Tesseract OCR is required for automatic conversion.\n"
                "Please wait for the Tesseract installer to finish or restart the app.",
            )
            return
        key = (self.pdf.path, page_no)
        if key in self._ocr_workers:
            return
        if not force and self.pdf.has_ocr(page_no):
            return

        self.voice_badge.setText(f"Auto-OCR: Page {page_no + 1}...")
        self.statusBar().showMessage(f"Running Bengali + English OCR on page {page_no + 1} ({reason})...")
        worker = OcrWorker(self.pdf.path, page_no, reason)
        worker.finished_ocr.connect(self._on_ocr_done)
        worker.failed_ocr.connect(self._on_ocr_failed)
        self._ocr_workers[key] = worker
        worker.start()

    def _on_ocr_done(self, pdf_path: str, page_no: int, blocks: list, reason: str) -> None:
        key = (pdf_path, page_no)
        self._ocr_workers.pop(key, None)
        # Apply OCR result to the exact matching open tab session
        target_sess = next((s for s in self.sessions if s.pdf.path == pdf_path), None)
        if not target_sess or not target_sess.pdf.doc or page_no >= target_sess.pdf.page_count:
            return
        target_sess.pdf.set_ocr_blocks(page_no, blocks)

        if self.pdf is target_sess.pdf:
            self.voice_badge.setText(f"OCR Ready ({len(blocks)} blocks)")
            self.statusBar().showMessage(
                f"OCR complete on page {page_no + 1}: {len(blocks)} text blocks extracted ({reason}).",
                5000,
            )
            if self._pending_read_after_ocr == key:
                self._pending_read_after_ocr = None
                self.read_page()
            if page_no + 1 < self.pdf.page_count:
                self._maybe_auto_ocr(page_no + 1)

    def _on_ocr_failed(self, pdf_path: str, page_no: int, err: str) -> None:
        key = (pdf_path, page_no)
        self._ocr_workers.pop(key, None)
        if self._pending_read_after_ocr == key:
            self._pending_read_after_ocr = None
        if self.pdf.path == pdf_path:
            self.voice_badge.setText("OCR Error")
            self.statusBar().showMessage(f"OCR failed on page {page_no + 1}: {err}", 6000)

    def run_ocr_all_pages(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        if not ocr_engine.is_ocr_available():
            QMessageBox.warning(self, "OCR Unavailable", "Tesseract OCR is not installed yet.")
            return
        total = self.pdf.page_count
        prog = QProgressDialog("Converting all pages with Bengali + English OCR...", "Cancel", 0, total, self)
        prog.setWindowTitle("Document OCR")
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.show()
        converted = 0
        try:
            for i in range(total):
                if prog.wasCanceled():
                    break
                prog.setValue(i)
                prog.setLabelText(f"Running OCR on page {i + 1} of {total}...")
                blocks = ocr_engine.ocr_page(self.pdf.doc[i])
                self.pdf.set_ocr_blocks(i, blocks)
                converted += 1
            prog.setValue(total)
        except Exception as e:
            QMessageBox.warning(self, "OCR Error", str(e))
            return
        self.voice_badge.setText(f"OCR Ready ({converted}/{total} pages)")
        self.statusBar().showMessage(f"OCR completed on {converted} pages.", 5000)

    # ---------------- Editing ----------------
    def _on_right_click(self, x: float, y: float, global_pos) -> None:
        if not self.pdf.doc:
            return
        blk = self.pdf.block_at(self.page_no, x, y)
        menu = QMenu(self)
        if blk:
            menu.addAction("▶  Read from Here", lambda: self.read_from_block(blk, all_pages=False))
            menu.addAction(
                "▶  Read from Here (to End of Document)",
                lambda: self.read_from_block(blk, all_pages=True),
            )
            menu.addSeparator()
            menu.addAction("Edit This Text", lambda: self._edit_block(blk))
            menu.addAction("Copy Text", lambda: QApplication.clipboard().setText(blk.text))
            menu.addSeparator()
        else:
            menu.addAction(
                "Run OCR on This Page",
                lambda: self._start_ocr(self.page_no, "Manual OCR", force=True),
            )
            menu.addSeparator()
        menu.addAction("Add Text Here", lambda: self._add_text_at(x, y))
        menu.exec(global_pos)

    def _edit_block(self, blk) -> None:
        dlg = TextDialog(self, "Edit Text Block", blk.text, blk.size, blk.color)
        if dlg.exec():
            text, size, color = dlg.values()
            self._apply(
                lambda: self.pdf.replace_block(self.page_no, blk.rect, text, size, color)
            )

    def _add_text_at(self, x: float, y: float) -> None:
        dlg = TextDialog(self, "Add New Text", "", 12, (0, 0, 0))
        if dlg.exec() and dlg.values()[0].strip():
            text, size, color = dlg.values()
            self._apply(lambda: self.pdf.add_text(self.page_no, x, y, text, size, color))

    def _on_click(self, x: float, y: float) -> None:
        if not self.pdf.doc:
            return
        if self.mode == "edit":
            blk = self.pdf.block_at(self.page_no, x, y)
            if not blk:
                self.statusBar().showMessage(
                    "No text block here. Try running OCR Page if this is a scanned document.", 3500
                )
                return
            self._edit_block(blk)
        elif self.mode == "add":
            self._add_text_at(x, y)
        else:
            self.read_from_point(x, y)

    def _apply(self, fn) -> None:
        try:
            fn()
        except Exception as e:
            self.pdf.undo()
            QMessageBox.warning(self, "Edit Failed", str(e))
        self._render_cache.clear()
        self.render()
        self._title()

    # ---------------- Read Aloud ----------------
    def _chunks_for_page(self, page_no: int, start_y: float | None = None):
        items = []
        page_h = self.pdf.doc[page_no].rect.height if self.pdf.doc else 0
        top_margin = page_h * 0.055
        bot_margin = page_h * 0.945
        for blk in self.pdf.blocks(page_no):
            if start_y is not None and blk.rect.y1 < start_y:
                continue
            # Smart Skip: bypass running page headers/footers unless user clicked them directly
            if self.smart_skip_enabled and start_y is None and page_h > 0:
                is_margin = blk.rect.y1 <= top_margin or blk.rect.y0 >= bot_margin
                if is_margin and len(blk.text.strip()) < 90:
                    continue
            items.append((blk.text, (page_no, blk.rect)))
        return items

    def read_page(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        key = (self.pdf.path, self.page_no)
        if key in self._ocr_workers:
            self._pending_read_after_ocr = key
            self.statusBar().showMessage("Waiting for Auto-OCR to finish, then reading aloud...")
            return
        chunks = self._chunks_for_page(self.page_no)
        if not chunks and ocr_engine.is_ocr_available() and not self.pdf.has_ocr(self.page_no):
            self._pending_read_after_ocr = key
            self._start_ocr(self.page_no, "Auto-OCR for Read Aloud", force=True)
            return
        self._start_reading(chunks)

    def read_from_block(self, blk, all_pages: bool = False) -> None:
        if not all_pages and self.reader.seek_to_tag_if_loaded((self.page_no, blk.rect)):
            return
        items = self._chunks_for_page(self.page_no, blk.rect.y0)
        if all_pages:
            for p in range(self.page_no + 1, self.pdf.page_count):
                items += self._chunks_for_page(p)
        self._start_reading(items)

    def read_from_point(self, x: float, y: float) -> None:
        blk = self.pdf.block_at(self.page_no, x, y)
        if blk:
            self.read_from_block(blk, all_pages=False)

    def read_from_here(self) -> None:
        if not self.pdf.doc:
            return
        chunks = []
        for p in range(self.page_no, self.pdf.page_count):
            chunks += self._chunks_for_page(p)
        self._start_reading(chunks)

    def _start_reading(self, chunks) -> None:
        if not chunks:
            QMessageBox.information(
                self,
                "No Readable Text",
                "No text could be extracted from this page.\n"
                "Click 'OCR Page' to convert scanned or shape-only text.",
            )
            return
        self.voice_badge.setText("Preparing Voice...")
        self.statusBar().showMessage("Synthesising natural neural voice...")
        self.reader.speak(chunks)

    def stop_reading(self) -> None:
        self.reader.stop()
        self._set_highlight(None)
        self.voice_badge.setText("Idle")

    def _on_read_finished(self) -> None:
        self._set_highlight(None)
        self.voice_badge.setText("Finished")
        self.statusBar().showMessage("Finished reading.", 3000)

    def _on_chunk(self, tag, voice: str) -> None:
        page_no, rect = tag
        if page_no != self.page_no:
            self.goto(page_no)
        self._set_highlight(rect)
        short_voice = voice.split("-")[-1].replace("Neural", "") if voice else "Voice"
        self.voice_badge.setText(f"Speaking · {short_voice}")
        self.statusBar().showMessage(f"Reading aloud with {short_voice} (Page {page_no + 1})")
        z = self.zoom
        self.scroll.ensureVisible(int(rect.x0 * z), int(rect.y1 * z), 50, 140)

    # ---------------- PDF Utility Suite ----------------
    def tool_export_mp3(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            QMessageBox.information(self, "Export Audio", "Open a PDF first to export audio.")
            return
        scope, ok = QInputDialog.getItem(
            self,
            "Export Audio (MP3 Audiobook)",
            "What would you like to export as MP3?",
            ["Current Page Only", "Entire Document (All Pages)"],
            0,
            False,
        )
        if not ok:
            return
        default_name = f"{Path(self.pdf.path).stem}.mp3"
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save MP3 Audiobook", str(Path(self.pdf.path).with_name(default_name)), "MP3 Audio (*.mp3)"
        )
        if not dst:
            return
        pages = [self.page_no] if scope.startswith("Current") else list(range(self.pdf.page_count))
        items = []
        for p in pages:
            items += self._chunks_for_page(p)
        if not items:
            QMessageBox.warning(self, "No Text", "No readable text found. Run OCR first on scanned PDFs.")
            return
        prog = QProgressDialog("Exporting MP3 audiobook...", "Cancel", 0, 100, self)
        prog.setWindowTitle("Export Audio (MP3)")
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.show()

        def cb(done: int, total: int) -> bool:
            QApplication.processEvents()
            prog.setMaximum(max(total, 1))
            prog.setValue(done)
            prog.setLabelText(f"Synthesizing segment {done + 1} of {total}...")
            return not prog.wasCanceled()

        try:
            segs = export_items_to_mp3(
                items,
                dst,
                self.reader.bn_voice,
                self.reader.en_voice,
                self.reader.rate,
                skip_urls=self.smart_skip_enabled,
                progress_cb=cb,
            )
            prog.setValue(prog.maximum())
        except Exception as e:
            prog.close()
            QMessageBox.warning(self, "Export Failed", str(e))
            return
        QMessageBox.information(
            self,
            "MP3 Export Complete",
            f"Exported {segs} audio segment(s) cleanly to:\n{dst}",
        )

    def tool_word_to_pdf(self) -> None:
        src, _ = QFileDialog.getOpenFileName(
            self, "Select Word Document", "", "Word Documents (*.docx *.doc)"
        )
        if not src:
            return
        default_out = str(Path(src).with_suffix(".pdf"))
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save Converted PDF", default_out, "PDF Files (*.pdf)"
        )
        if not dst:
            return
        self.statusBar().showMessage("Converting Word document to PDF...")
        try:
            pdf_tools.word_to_pdf(src, dst)
        except Exception as e:
            QMessageBox.critical(self, "Word to PDF Failed", str(e))
            return
        self.statusBar().showMessage(f"Converted to {Path(dst).name}", 4000)
        if (
            QMessageBox.question(self, "Conversion Complete", f"Saved to:\n{dst}\n\nOpen it now?")
            == QMessageBox.StandardButton.Yes
        ):
            self.load_pdf(dst)

    def tool_merge_pdfs(self) -> None:
        dlg = MergeDialog(self)
        if not dlg.exec():
            return
        paths = dlg.selected_paths()
        if len(paths) < 2:
            QMessageBox.warning(self, "Merge PDFs", "Please add at least two PDF files.")
            return
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save Merged PDF", str(Path(paths[0]).with_name("merged.pdf")), "PDF Files (*.pdf)"
        )
        if not dst:
            return
        try:
            count = pdf_tools.merge_pdfs(paths, dst)
        except Exception as e:
            QMessageBox.critical(self, "Merge Failed", str(e))
            return
        if (
            QMessageBox.question(
                self, "Merge Complete", f"Merged {len(paths)} PDFs ({count} pages) into:\n{dst}\n\nOpen it now?"
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.load_pdf(dst)

    def tool_extract_pages(self) -> None:
        src = self.pdf.path
        if not src:
            src, _ = QFileDialog.getOpenFileName(self, "Select PDF to Split", "", "PDF Files (*.pdf)")
            if not src:
                return
        with pymupdf.open(src) as d:
            total = d.page_count
        spec, ok = QInputDialog.getText(
            self,
            "Split / Extract Pages",
            f"Enter pages to extract (1–{total}, e.g. 1-3, 5):",
            text=f"1-{min(total, 2)}",
        )
        if not ok or not spec.strip():
            return
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save Extracted PDF", str(Path(src).with_name(f"{Path(src).stem}_extracted.pdf")), "PDF Files (*.pdf)"
        )
        if not dst:
            return
        try:
            count = pdf_tools.extract_pages(src, spec, dst)
        except Exception as e:
            QMessageBox.critical(self, "Extract Failed", str(e))
            return
        if (
            QMessageBox.question(
                self, "Extract Complete", f"Extracted {count} page(s) to:\n{dst}\n\nOpen it now?"
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.load_pdf(dst)

    def tool_images_to_pdf(self) -> None:
        imgs, _ = QFileDialog.getOpenFileNames(
            self, "Select Images", "", "Images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff)"
        )
        if not imgs:
            return
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save PDF", str(Path(imgs[0]).with_suffix(".pdf")), "PDF Files (*.pdf)"
        )
        if not dst:
            return
        try:
            count = pdf_tools.images_to_pdf(imgs, dst)
        except Exception as e:
            QMessageBox.critical(self, "Images to PDF Failed", str(e))
            return
        if (
            QMessageBox.question(
                self, "PDF Created", f"Combined {count} image(s) into:\n{dst}\n\nOpen it now?"
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.load_pdf(dst)

    def tool_compress_pdf(self) -> None:
        src = self.pdf.path
        if not src:
            src, _ = QFileDialog.getOpenFileName(self, "Select PDF to Compress", "", "PDF Files (*.pdf)")
            if not src:
                return
        dst, _ = QFileDialog.getSaveFileName(
            self,
            "Save Compressed PDF",
            str(Path(src).with_name(f"{Path(src).stem}_compressed.pdf")),
            "PDF Files (*.pdf)",
        )
        if not dst:
            return
        try:
            before, after = pdf_tools.compress_pdf(src, dst)
        except Exception as e:
            QMessageBox.critical(self, "Compress Failed", str(e))
            return
        pct = max(0.0, (1 - after / max(before, 1)) * 100)
        QMessageBox.information(
            self,
            "Compression Complete",
            f"Original: {before / 1024:.1f} KB\n"
            f"Compressed: {after / 1024:.1f} KB ({pct:.1f}% smaller)\n\n"
            f"Saved to:\n{dst}",
        )

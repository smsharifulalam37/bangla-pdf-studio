"""BanglaPDF Studio — Production Bengali & English PDF Reader, Editor, Auto-OCR & Voice Studio."""
from __future__ import annotations

import base64
import logging
import os
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pymupdf
from PySide6.QtCore import QByteArray, QEvent, QPoint, QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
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
    QStyle,
    QStyleOptionSlider,
    QTabBar,
    QTabWidget,
    QTextEdit,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import ocr_engine, pdf_tools
from .icon import create_app_icon
from .pdf_engine import PasswordRequiredError, PdfDocument
from .settings_store import SettingsStore
from .theme import STUDIO_QSS
from .tts_engine import BN_VOICES, EN_VOICES, SPEED_MAP, Reader, export_items_to_mp3

log = logging.getLogger("banglapdf.ui")
EDITOR_FONT = "Nirmala UI"
_MAX_RENDER_CACHE = 20

# Precomputed 256-entry uint8 LUTs for fast (20x) zero-bloat reading themes
_SEPIA_R = np.clip(np.arange(256) * 0.97, 0, 255).astype(np.uint8)
_SEPIA_G = np.clip(np.arange(256) * 0.93, 0, 255).astype(np.uint8)
_SEPIA_B = np.clip(np.arange(256) * 0.82, 0, 255).astype(np.uint8)
_NIGHT_LUT = np.clip((255.0 - np.arange(256)) * 0.86 + 18.0, 0, 255).astype(np.uint8)

_TEXT_INPUT_TYPES = (QLineEdit, QAbstractSpinBox, QPlainTextEdit, QTextEdit)
# Holds any non-cancellable worker still winding down after closeEvent so Qt never aborts
_DETACHED_THREADS: set[QThread] = set()


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


class ClickableSlider(QSlider):
    """QSlider supporting both instant click-on-track seeking AND smooth handle dragging."""

    clicked_value = Signal(int)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            handle = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self
            )
            if handle.contains(e.position().toPoint()):
                super().mousePressEvent(e)
                return
            groove = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self
            )
            span = max(groove.width() - handle.width(), 1)
            pos = e.position().x() - groove.x() - handle.width() / 2.0
            val = QStyle.sliderValueFromPosition(
                self.minimum(), self.maximum(), int(round(pos)), span
            )
            self.setValue(val)
            self.clicked_value.emit(val)
            # Delegate to super so subsequent mouseMove/mouseRelease drag scrubbing works!
            super().mousePressEvent(e)
            return
        super().mousePressEvent(e)


class OcrWorker(QThread):
    """Cancellable background Tesseract OCR worker for one page."""

    finished_ocr = Signal(str, int, int, list, str)  # norm_path, doc_gen, page_no, blocks, reason
    failed_ocr = Signal(str, int, int, str)          # norm_path, doc_gen, page_no, error

    def __init__(
        self,
        pdf_path: str,
        doc_gen: int,
        page_no: int,
        reason: str,
        password: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.pdf_path = pdf_path
        self.norm_path = _norm(pdf_path)
        self.doc_gen = doc_gen
        self.page_no = page_no
        self.reason = reason
        self.password = password
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            with pymupdf.open(self.pdf_path) as doc:
                if doc.needs_pass and self.password:
                    doc.authenticate(self.password)
                if self.page_no >= doc.page_count:
                    return
                blocks = ocr_engine.ocr_page(doc[self.page_no], cancel_event=self.cancel_event)
            if not self.cancel_event.is_set():
                self.finished_ocr.emit(
                    self.norm_path, self.doc_gen, self.page_no, blocks, self.reason
                )
        except InterruptedError:
            pass
        except Exception as e:
            if not self.cancel_event.is_set():
                self.failed_ocr.emit(self.norm_path, self.doc_gen, self.page_no, str(e))


class TaskWorker(QThread):
    """Reusable cancellable background worker for long OCR/PDF/Audio tasks."""

    progress = Signal(int, int, str)   # done, total, label
    succeeded = Signal(object)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, fn, parent=None) -> None:
        super().__init__(parent)
        self._fn = fn
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        def report(done: int, total: int, label: str = "") -> bool:
            self.progress.emit(done, total, label)
            return not self.cancel_event.is_set()

        try:
            res = self._fn(report, self.cancel_event)
            if self.cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.succeeded.emit(res)
        except InterruptedError:
            self.cancelled.emit()
        except Exception as e:
            if self.cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.failed.emit(str(e))


@dataclass
class TabSession:
    """State for one open PDF tab."""

    pdf: PdfDocument
    page_no: int = 0
    zoom: float = 1.35
    doc_gen: int = 0
    render_cache: OrderedDict[tuple[int, int, str, int], QPixmap] = field(
        default_factory=OrderedDict
    )


class PageView(QWidget):
    clicked = Signal(float, float)                # PDF x, y
    right_clicked = Signal(float, float, object)  # PDF x, y, global QPoint

    def __init__(self) -> None:
        super().__init__()
        self.pixmap: QPixmap | None = None
        self.zoom = 1.35
        self.highlight: pymupdf.Rect | None = None
        self.hover: pymupdf.Rect | None = None
        self.search_rects: list[pymupdf.Rect] = []
        self.active_search_rect: pymupdf.Rect | None = None
        self.setMouseTracking(True)
        self.hover_lookup = None

    def set_pixmap(self, pm: QPixmap, zoom: float) -> None:
        self.pixmap, self.zoom = pm, zoom
        # Respect HiDPI devicePixelRatio so widget logical size stays crisp & accurate
        logical_size = pm.deviceIndependentSize().toSize()
        self.setFixedSize(logical_size)
        self.update()

    def _qrect(self, r: pymupdf.Rect) -> QRectF:
        z = self.zoom
        return QRectF(r.x0 * z, r.y0 * z, r.width * z, r.height * z)

    def paintEvent(self, _) -> None:
        if not self.pixmap:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.drawPixmap(0, 0, self.pixmap)
        for sr in self.search_rects:
            p.fillRect(self._qrect(sr), QColor(249, 115, 22, 80))
        if self.active_search_rect is not None:
            p.fillRect(self._qrect(self.active_search_rect), QColor(249, 115, 22, 135))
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
        else:
            # Let MiddleButton propagate to QScrollArea viewport for drag-pan!
            e.ignore()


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
        r, g, b = (max(0, min(255, round(c * 255))) for c in self.color)
        fg = "white" if (r + g + b) < 380 else "black"
        self.color_btn.setStyleSheet(
            f"background: rgb({r},{g},{b}); color: {fg}; border-radius: 6px; padding: 5px 12px;"
        )

    def _pick(self) -> None:
        r, g, b = (max(0, min(255, round(c * 255))) for c in self.color)
        c = QColorDialog.getColor(QColor(r, g, b), self)
        if c.isValid():
            self.color = (c.redF(), c.greenF(), c.blueF())
            self._paint_btn()

    def values(self):
        return self.edit.toPlainText(), self.size.value(), self.color


class MergeDialog(QDialog):
    """Select, drag-and-drop, and reorder multiple PDFs to merge."""

    def __init__(self, parent, start_dir: str = "", open_paths: list[str] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Merge PDFs")
        self.resize(580, 400)
        self.setAcceptDrops(True)
        self._start_dir = start_dir

        self.list_widget = QListWidget()
        self.list_widget.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.list_widget.viewport().installEventFilter(self)

        btn_add = QPushButton("+ Add PDFs")
        btn_add.setObjectName("primaryBtn")
        btn_add.clicked.connect(self._add_files)

        btn_open = QPushButton("Add Open Tabs")
        btn_open.setEnabled(bool(open_paths))
        btn_open.clicked.connect(lambda: self._append_paths(open_paths or []))

        btn_remove = QPushButton("Remove")
        btn_remove.clicked.connect(self._remove_selected)

        btn_up = QPushButton("Up")
        btn_up.clicked.connect(lambda: self._move(-1))

        btn_down = QPushButton("Down")
        btn_down.clicked.connect(lambda: self._move(1))

        controls = QHBoxLayout()
        controls.addWidget(btn_add)
        controls.addWidget(btn_open)
        controls.addWidget(btn_remove)
        controls.addStretch()
        controls.addWidget(btn_up)
        controls.addWidget(btn_down)

        hint = QLabel("Drag items (or drop PDF files from Explorer) to set merge order.")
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

    def eventFilter(self, obj, event) -> bool:
        if obj is self.list_widget.viewport():
            if event.type() == QEvent.Type.DragEnter and event.mimeData().hasUrls():
                if any(u.toLocalFile().lower().endswith(".pdf") for u in event.mimeData().urls()):
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Type.Drop and event.mimeData().hasUrls():
                paths = [
                    u.toLocalFile()
                    for u in event.mimeData().urls()
                    if u.toLocalFile().lower().endswith(".pdf")
                ]
                if paths:
                    self._append_paths(paths)
                    event.acceptProposedAction()
                    return True
        return super().eventFilter(obj, event)

    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            if any(u.toLocalFile().lower().endswith(".pdf") for u in e.mimeData().urls()):
                e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        paths = [
            u.toLocalFile()
            for u in e.mimeData().urls()
            if u.toLocalFile().lower().endswith(".pdf")
        ]
        self._append_paths(paths)

    def _append_paths(self, paths: list[str]) -> None:
        for p in paths:
            if not os.path.isfile(p):
                continue
            pg_str = ""
            try:
                with pymupdf.open(p) as d:
                    pg_str = f" ({d.page_count}p)"
            except Exception:
                pass
            item = QListWidgetItem(f"{Path(p).name}{pg_str}   —   {p}")
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.list_widget.addItem(item)

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select PDF Files to Merge", self._start_dir, "PDF Files (*.pdf)"
        )
        self._append_paths(paths)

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
    def __init__(self, settings: SettingsStore | None = None) -> None:
        super().__init__()
        self.setWindowTitle("BanglaPDF Studio")
        self.setWindowIcon(create_app_icon())
        self.setStyleSheet(STUDIO_QSS)
        self.setAcceptDrops(True)

        self.settings = settings if settings is not None else SettingsStore()
        self.sessions: list[TabSession] = []
        self._active_idx = -1
        self.pdf = PdfDocument()
        self.page_no = 0
        self._reading_page_no = 0
        self.zoom = 1.35
        self.mode = "read"
        self.auto_ocr_enabled = bool(self.settings.data.get("auto_ocr", True))
        self.smart_skip_enabled = bool(self.settings.data.get("smart_skip", True))
        self.reading_theme = str(self.settings.data.get("reading_theme", "Original"))

        # Thread lifecycle management (never destroy running QThreads!)
        self._ocr_workers: dict[tuple[str, int, int], OcrWorker] = {}
        self._live_threads: set[QThread] = set()
        self._pending_read_after_ocr: tuple[str, int, int, bool] | None = None
        self._continuous_read = False
        self._render_cache: OrderedDict[tuple[int, int, str, int], QPixmap] = OrderedDict()

        # Search & scroll state
        self._search_hits: list[tuple[int, pymupdf.Rect]] = []
        self._search_idx = -1
        self._last_search_query = ""
        self._seeking = False
        self._pan_active = False
        self._pan_start = QPoint()
        self._wheel_turn_ts = 0.0

        # Debounced position save & lazy thumbnail timer
        self._pos_save_timer = QTimer(self)
        self._pos_save_timer.setSingleShot(True)
        self._pos_save_timer.setInterval(800)
        self._pos_save_timer.timeout.connect(self._save_active_session_state)

        self._thumb_next = 0
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setInterval(15)
        self._thumb_timer.timeout.connect(self._render_thumb_batch)

        self.reader = Reader(self)
        self.reader.skip_urls = self.smart_skip_enabled
        self.reader.chunk_started.connect(self._on_chunk)
        self.reader.progress_changed.connect(self._on_audio_progress)
        self.reader.state_changed.connect(self._on_reader_state)
        self.reader.finished.connect(self._on_read_finished)
        self.reader.error.connect(self._on_reader_error)

        self._build_menus()
        self._build_toolbar()
        self._build_body()
        self._build_statusbar()
        self._apply_saved_settings()
        self._restore_window_geometry()
        self._sync_action_states()

        # Focus-safe global shortcut filter (prevents Space/Esc/Ctrl+Z hijacking inputs)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        self.statusBar().showMessage("Ready — Open a PDF, drop a file here, or pick a recent document.")

    # ---------------- Focus-Safe Keyboard & Viewport Event Filter ----------------
    def eventFilter(self, obj, event) -> bool:
        etype = event.type()

        # 1. Focus-safe keyboard shortcuts (never intercept when a menu/combo popup is open!)
        if etype == QEvent.Type.KeyPress and self.isActiveWindow() and QApplication.activePopupWidget() is None:
            focus = QApplication.focusWidget()
            in_text_input = isinstance(focus, _TEXT_INPUT_TYPES)
            key = event.key()
            mods = event.modifiers()

            if key == Qt.Key.Key_Escape:
                if self.search_bar.isVisible():
                    self._hide_search_bar()
                    return True
                if self.reader.active and not in_text_input:
                    self.stop_reading()
                    return True

            if not in_text_input and key == Qt.Key.Key_Z and mods == Qt.KeyboardModifier.ControlModifier:
                if self.pdf.doc and self.pdf.can_undo:
                    self.undo()
                    return True

            if not in_text_input and not isinstance(focus, (QComboBox, QAbstractButton)):
                if key == Qt.Key.Key_Space and mods == Qt.KeyboardModifier.NoModifier:
                    if self.reader.active:
                        self.reader.pause_resume()
                        return True
                elif key in (Qt.Key.Key_PageUp, Qt.Key.Key_Left) and mods == Qt.KeyboardModifier.NoModifier:
                    if self.pdf.doc and not isinstance(focus, QTreeWidget):
                        self.goto(self.page_no - 1)
                        return True
                elif key in (Qt.Key.Key_PageDown, Qt.Key.Key_Right) and mods == Qt.KeyboardModifier.NoModifier:
                    if self.pdf.doc and not isinstance(focus, QTreeWidget):
                        self.goto(self.page_no + 1)
                        return True
                elif key == Qt.Key.Key_Home and mods == Qt.KeyboardModifier.NoModifier:
                    if self.pdf.doc and not isinstance(focus, QTreeWidget):
                        self.goto(0)
                        return True
                elif key == Qt.Key.Key_End and mods == Qt.KeyboardModifier.NoModifier:
                    if self.pdf.doc and not isinstance(focus, QTreeWidget):
                        self.goto(self.pdf.page_count - 1)
                        return True
                elif key == Qt.Key.Key_Left and mods == Qt.KeyboardModifier.AltModifier:
                    if self.reader.active:
                        self.reader.skip_prev()
                        return True
                elif key == Qt.Key.Key_Right and mods == Qt.KeyboardModifier.AltModifier:
                    if self.reader.active:
                        self.reader.skip_next()
                        return True

        # 2. Global release guard so middle-drag pan never gets stuck outside the viewport
        if self._pan_active:
            if etype == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.MiddleButton:
                self._pan_active = False
                self.scroll.viewport().unsetCursor()
                return True
            if etype == QEvent.Type.MouseMove:
                if not (event.buttons() & Qt.MouseButton.MiddleButton):
                    self._pan_active = False
                    self.scroll.viewport().unsetCursor()
                else:
                    cur = event.globalPosition().toPoint()
                    diff = cur - self._pan_start
                    self._pan_start = cur
                    hb = self.scroll.horizontalScrollBar()
                    vb = self.scroll.verticalScrollBar()
                    hb.setValue(hb.value() - diff.x())
                    vb.setValue(vb.value() - diff.y())
                    return True

        # 3. Viewport Ctrl+Wheel zoom, wheel-boundary page turning & Middle-mouse drag-pan
        if hasattr(self, "scroll") and (obj is self.scroll.viewport() or obj is self.view):
            if etype == QEvent.Type.Wheel:
                delta = event.angleDelta().y()
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    if self.pdf.doc:
                        factor = 1.15 if delta > 0 else (1.0 / 1.15)
                        self.set_zoom(self.zoom * factor)
                        return True
                elif self.pdf.doc and delta != 0 and event.modifiers() == Qt.KeyboardModifier.NoModifier:
                    import time as _time
                    vb = self.scroll.verticalScrollBar()
                    now = _time.monotonic()
                    if now - self._wheel_turn_ts >= 0.28:
                        if delta < 0 and vb.value() >= vb.maximum() and self.page_no + 1 < self.pdf.page_count:
                            self._wheel_turn_ts = now
                            self.goto(self.page_no + 1)
                            return True
                        if delta > 0 and vb.value() <= vb.minimum() and self.page_no > 0:
                            self._wheel_turn_ts = now
                            self.goto(self.page_no - 1)
                            vb.setValue(vb.maximum())
                            return True
            elif etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.MiddleButton:
                self._pan_active = True
                self._pan_start = event.globalPosition().toPoint()
                self.scroll.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
                return True

        return super().eventFilter(obj, event)

    # ---------------- Menus & Toolbar ----------------
    def _act(
        self,
        text: str,
        slot,
        shortcut: str | None = None,
        checkable: bool = False,
        tooltip: str | None = None,
    ) -> QAction:
        a = QAction(text, self)
        a.triggered.connect(slot)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        a.setCheckable(checkable)
        if tooltip:
            a.setToolTip(tooltip)
        return a

    def _build_menus(self) -> None:
        mb = self.menuBar()

        # File
        m_file = mb.addMenu("&File")
        self.act_open = self._act("Open PDF...", self.open_file, "Ctrl+O")
        self.recent_menu = QMenu("Recent Files", self)
        self.act_save = self._act("Save", self.save_file, "Ctrl+S")
        self.act_save_as = self._act("Save As...", self.save_as, "Ctrl+Shift+S")
        self.act_close_tab = self._act("Close Current PDF", self.close_current_tab, "Ctrl+W")
        self.act_close_all = self._act("Close All PDFs", self.close_all_tabs)
        self.act_props = self._act("Document Properties...", self.show_doc_properties)
        self.act_undo = self._act("Undo (Ctrl+Z)", self.undo)  # Focus-safe via eventFilter
        m_file.addAction(self.act_open)
        m_file.addMenu(self.recent_menu)
        m_file.addSeparator()
        m_file.addActions([self.act_save, self.act_save_as])
        m_file.addSeparator()
        m_file.addActions([self.act_close_tab, self.act_close_all, self.act_props])
        m_file.addSeparator()
        m_file.addAction(self.act_undo)
        m_file.addSeparator()
        m_file.addAction(self._act("Exit", self.close, "Ctrl+Q"))
        self._refresh_recent_menu()

        # Edit
        m_edit = mb.addMenu("&Edit")
        self.mode_actions = {
            "read": self._act("Read", lambda: self.set_mode("read"), None, True, "Read Mode — click any paragraph to read aloud"),
            "edit": self._act("Edit Text", lambda: self.set_mode("edit"), "Ctrl+E", True, "Edit Bengali or English text blocks (Ctrl+E)"),
            "add": self._act("Add Text", lambda: self.set_mode("add"), "Ctrl+T", True, "Place new text anywhere on the page (Ctrl+T)"),
        }
        self.mode_actions["read"].setChecked(True)
        self.act_find = self._act("Find in Document...", self.show_search_bar, "Ctrl+F")
        self.act_copy_page = self._act("Copy Current Page Text", self.copy_current_page_text, "Ctrl+Shift+C")
        self.act_rot_r = self._act("Rotate Page 90° Right", lambda: self.rotate_current(90), "Ctrl+R")
        self.act_rot_l = self._act("Rotate Page 90° Left", lambda: self.rotate_current(-90))
        self.act_del_page = self._act("Delete Current Page...", self.delete_current_page)
        m_edit.addActions(list(self.mode_actions.values()))
        m_edit.addSeparator()
        m_edit.addActions([self.act_find, self.act_copy_page])
        m_edit.addSeparator()
        m_edit.addActions([self.act_rot_r, self.act_rot_l, self.act_del_page])

        # View
        m_view = mb.addMenu("&View")
        self.act_sidebar = self._act("Pages Sidebar", self._toggle_sidebar, "Ctrl+B", True)
        self.act_sidebar.setChecked(bool(self.settings.data.get("sidebar_visible", True)))
        self.act_zoom_in = self._act("Zoom In", lambda: self.set_zoom(self.zoom * 1.2), "Ctrl+=")
        self.act_zoom_out = self._act("Zoom Out", lambda: self.set_zoom(self.zoom / 1.2), "Ctrl+-")
        self.act_zoom_100 = self._act("Actual Size (100%)", lambda: self.set_zoom(1.0), "Ctrl+1")
        self.act_fit_width = self._act("Fit Width", self.fit_width, "Ctrl+0")
        self.act_fit_page = self._act("Fit Page", self.fit_page, "Ctrl+2")
        self.act_fullscreen = self._act("Fullscreen", self._toggle_fullscreen, "F11", True)
        m_view.addAction(self.act_sidebar)
        m_view.addSeparator()
        m_view.addActions([
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_zoom_100,
            self.act_fit_width,
            self.act_fit_page,
        ])
        m_view.addSeparator()
        m_view.addAction(self.act_fullscreen)

        # OCR
        m_ocr = mb.addMenu("&OCR")
        self.act_auto_ocr = self._act("Auto-OCR Scanned / Damaged Pages", self._toggle_auto_ocr, checkable=True)
        self.act_auto_ocr.setChecked(self.auto_ocr_enabled)
        self.act_ocr_page = self._act(
            "OCR Page",
            self.run_ocr_current_page,
            "Ctrl+Shift+O",
            tooltip="Run Bengali + English Tesseract OCR on current page (Ctrl+Shift+O)",
        )
        self.act_ocr_doc = self._act("Run OCR on Entire Document...", self.run_ocr_all_pages)
        self.act_searchable_pdf = self._act("Save as Searchable PDF (Bake OCR)...", self.tool_bake_searchable_pdf)
        m_ocr.addActions([self.act_auto_ocr, self.act_ocr_page, self.act_ocr_doc, self.act_searchable_pdf])

        # Tools
        m_tools = mb.addMenu("&Tools")
        self.act_export_mp3 = self._act("Export Audio (MP3 Audiobook)...", self.tool_export_mp3)
        self.act_export_txt = self._act("Export Extracted / OCR Text (.txt)...", self.tool_export_text)
        self.act_pdf_imgs = self._act("Export PDF Pages as Images...", self.tool_pdf_to_images)
        self.act_word_pdf = self._act("Word (.docx) to PDF...", self.tool_word_to_pdf)
        self.act_merge = self._act("Merge PDFs...", self.tool_merge_pdfs)
        self.act_split = self._act("Split / Extract Pages...", self.tool_extract_pages)
        self.act_img_pdf = self._act("Images to PDF...", self.tool_images_to_pdf)
        self.act_compress = self._act("Compress PDF...", self.tool_compress_pdf)
        m_tools.addActions([self.act_export_mp3, self.act_export_txt, self.act_pdf_imgs, self.act_searchable_pdf])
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
        self.act_read_page = self._act("Read Current Page", self.read_page, "F5")
        self.act_read_all = self._act("Read Continuously to End", self.read_from_here, "Shift+F5")
        self.act_smart_skip = self._act(
            "Smart Skip Headers, Footers & URLs", self._toggle_smart_skip, checkable=True
        )
        self.act_smart_skip.setChecked(self.smart_skip_enabled)
        self.act_prev_line = self._act("Previous Line (Alt+Left)", self.reader.skip_prev)
        self.act_next_line = self._act("Next Line / Skip (Alt+Right)", self.reader.skip_next)
        self.act_pause_menu = self._act("Pause / Resume (Space)", self.reader.pause_resume)
        self.act_stop_menu = self._act("Stop Reading (Esc)", self.stop_reading)
        m_read.addActions([self.act_read_page, self.act_read_all])
        m_read.addSeparator()
        m_read.addAction(self.act_smart_skip)
        m_read.addSeparator()
        m_read.addActions([self.act_prev_line, self.act_next_line, self.act_pause_menu, self.act_stop_menu])

        # Help
        m_help = mb.addMenu("&Help")
        m_help.addAction(self._act("Keyboard Shortcuts", self.show_shortcuts_dialog, "F1"))
        m_help.addAction(self._act("About BanglaPDF Studio", self.show_about_dialog))

    def _build_toolbar(self) -> None:
        tb = QToolBar("Main Toolbar")
        tb.setMovable(False)
        self.addToolBar(tb)

        tb.addAction(self.act_sidebar)
        tb.addSeparator()

        tb.addAction(self.act_open)
        tb.addAction(self.act_save)
        self.act_undo_tb = self._act("Undo", self.undo, tooltip="Undo last edit (Ctrl+Z)")
        tb.addAction(self.act_undo_tb)
        tb.addSeparator()

        self.act_prev_pg = self._act("◀", lambda: self.goto(self.page_no - 1), tooltip="Previous Page (PgUp)")
        tb.addAction(self.act_prev_pg)
        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setFixedWidth(74)
        self.page_spin.setKeyboardTracking(False)
        self.page_spin.valueChanged.connect(lambda v: self.goto(v - 1))
        tb.addWidget(self.page_spin)
        self.page_lbl = QLabel(" / 0 ")
        self.page_lbl.setObjectName("mutedLabel")
        tb.addWidget(self.page_lbl)
        self.act_next_pg = self._act("▶", lambda: self.goto(self.page_no + 1), tooltip="Next Page (PgDown)")
        tb.addAction(self.act_next_pg)
        tb.addSeparator()

        self.act_zout_tb = self._act("−", lambda: self.set_zoom(self.zoom / 1.2), tooltip="Zoom Out (Ctrl+-)")
        tb.addAction(self.act_zout_tb)
        self.zoom_lbl = QLabel(" — ")
        self.zoom_lbl.setObjectName("mutedLabel")
        tb.addWidget(self.zoom_lbl)
        self.act_zin_tb = self._act("+", lambda: self.set_zoom(self.zoom * 1.2), tooltip="Zoom In (Ctrl+=)")
        tb.addAction(self.act_zin_tb)
        self.act_fit_tb = self._act("Fit W", self.fit_width, tooltip="Fit Page Width (Ctrl+0)")
        self.act_fitp_tb = self._act("Fit P", self.fit_page, tooltip="Fit Whole Page (Ctrl+2)")
        tb.addActions([self.act_fit_tb, self.act_fitp_tb])
        tb.addSeparator()

        tb.addAction(self.mode_actions["read"])
        tb.addAction(self.mode_actions["edit"])
        tb.addAction(self.mode_actions["add"])
        tb.addSeparator()

        tb.addAction(self.act_ocr_page)
        self.act_find_tb = self._act("Find", self.show_search_bar, tooltip="Search Document (Ctrl+F)")
        tb.addAction(self.act_find_tb)

        self.theme_combo = QComboBox()
        self.theme_combo.addItems(["Original", "Warm Sepia", "Night Mode"])
        self.theme_combo.setFixedWidth(104)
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

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_welcome())
        self.stack.addWidget(self._build_workspace())
        root_lay.addWidget(self.stack, stretch=1)

        root_lay.addWidget(self._build_audio_bar())
        self.setCentralWidget(root)

    def _build_statusbar(self) -> None:
        self.ocr_badge = QLabel("")
        self.ocr_badge.setObjectName("ocrPill")
        self.ocr_badge.setVisible(False)
        self.statusBar().addPermanentWidget(self.ocr_badge)

    def _build_welcome(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame()
        card.setObjectName("welcomeCard")
        card.setFixedWidth(560)
        clay = QVBoxLayout(card)
        clay.setContentsMargins(34, 30, 34, 30)
        clay.setSpacing(12)

        title = QLabel("BanglaPDF Studio")
        title.setObjectName("welcomeTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        sub = QLabel(
            "Read, edit, search, and listen to Bengali & English PDFs with automatic OCR "
            "and built-in conversion tools."
        )
        sub.setObjectName("welcomeSub")
        sub.setWordWrap(True)
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)

        open_btn = QPushButton("Open PDF Document  (Ctrl+O)")
        open_btn.setObjectName("primaryBtn")
        open_btn.setFixedHeight(40)
        open_btn.clicked.connect(self.open_file)

        grid = QGridLayout()
        grid.setSpacing(8)
        quick = [
            ("Word to PDF", self.tool_word_to_pdf),
            ("Merge PDFs", self.tool_merge_pdfs),
            ("Images to PDF", self.tool_images_to_pdf),
            ("Compress PDF", self.tool_compress_pdf),
        ]
        for idx, (label, fn) in enumerate(quick):
            b = QPushButton(label)
            b.setFixedHeight(36)
            b.clicked.connect(fn)
            grid.addWidget(b, idx // 2, idx % 2)

        rec_lbl = QLabel("Recent Documents")
        rec_lbl.setObjectName("mutedLabel")
        self.recent_list = QListWidget()
        self.recent_list.setObjectName("recentList")
        self.recent_list.setMaximumHeight(140)
        self.recent_list.itemClicked.connect(self._on_recent_clicked)

        ocr_status = (
            "Auto-OCR Ready (Tesseract Bengali + English)"
            if ocr_engine.is_ocr_available()
            else "Tesseract OCR not detected (install UB-Mannheim.TesseractOCR)"
        )
        pill = QLabel(ocr_status)
        pill.setObjectName("badgePill")
        pill.setAlignment(Qt.AlignmentFlag.AlignCenter)

        clay.addWidget(title)
        clay.addWidget(sub)
        clay.addSpacing(4)
        clay.addWidget(open_btn)
        clay.addLayout(grid)
        clay.addSpacing(4)
        clay.addWidget(rec_lbl)
        clay.addWidget(self.recent_list)
        clay.addSpacing(4)
        clay.addWidget(pill, alignment=Qt.AlignmentFlag.AlignCenter)

        self._refresh_recent_list()
        outer.addWidget(card)
        return page

    def _on_recent_clicked(self, item: QListWidgetItem) -> None:
        p = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(p, str) and p:
            self.load_pdf(p)

    def _refresh_recent_list(self) -> None:
        self.recent_list.clear()
        files = self.settings.recent_files(limit=6)
        if not files:
            item = QListWidgetItem("No recent PDFs yet — open or drag a PDF here.")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.recent_list.addItem(item)
            return
        for p in files:
            pg, _ = self.settings.get_position(p)
            item = QListWidgetItem(f"{Path(p).name}   (Page {pg + 1})")
            item.setToolTip(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.recent_list.addItem(item)

    def _refresh_recent_menu(self) -> None:
        self.recent_menu.clear()
        files = self.settings.recent_files(limit=10)
        if not files:
            empty = self.recent_menu.addAction("(No recent documents)")
            empty.setEnabled(False)
            return
        for p in files:
            pg, _ = self.settings.get_position(p)
            act = self.recent_menu.addAction(f"{Path(p).name}  (Page {pg + 1})")
            act.setToolTip(p)
            act.triggered.connect(lambda _=False, path=p: self.load_pdf(path))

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
        self.tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tab_bar.customContextMenuRequested.connect(self._tab_context_menu)
        self.tab_bar.tabBarClicked.connect(lambda _: None)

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
        self.search_input.setPlaceholderText("Find Bengali or English text across document (Enter = Next, Esc = Close)...")
        self.search_input.returnPressed.connect(self._on_search_enter)
        self.search_count_lbl = QLabel("")
        self.search_count_lbl.setObjectName("mutedLabel")
        btn_s_prev = QPushButton("Prev")
        btn_s_prev.clicked.connect(lambda: self._step_search(-1))
        btn_s_next = QPushButton("Next")
        btn_s_next.clicked.connect(lambda: self._step_search(1))
        btn_s_close = QPushButton("Close")
        btn_s_close.clicked.connect(self._hide_search_bar)
        slay.addWidget(QLabel("Find:"))
        slay.addWidget(self.search_input, stretch=1)
        slay.addWidget(self.search_count_lbl)
        slay.addWidget(btn_s_prev)
        slay.addWidget(btn_s_next)
        slay.addWidget(btn_s_close)
        wlay.addWidget(self.search_bar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left Tabbed Sidebar: Pages | Outline
        self.sidebar = QTabWidget()
        self.sidebar.setObjectName("sideTabs")
        self.sidebar.setMinimumWidth(160)
        self.sidebar.setMaximumWidth(260)

        self.thumbs = QListWidget()
        self.thumbs.setObjectName("thumbList")
        self.thumbs.setViewMode(QListWidget.ViewMode.IconMode)
        self.thumbs.setFlow(QListWidget.Flow.TopToBottom)
        self.thumbs.setWrapping(False)
        self.thumbs.setIconSize(QSize(114, 150))
        self.thumbs.setGridSize(QSize(152, 184))
        self.thumbs.setUniformItemSizes(True)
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
        self.splitter.setSizes([185, 1020])
        wlay.addWidget(self.splitter, stretch=1)
        return wrapper

    def _build_audio_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("audioBar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(12, 6, 12, 7)
        outer.setSpacing(5)

        # Row 1: Scrubber + Elapsed / Total Time + Volume
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self.time_elapsed_lbl = QLabel("0:00")
        self.time_elapsed_lbl.setObjectName("mutedLabel")
        self.audio_slider = ClickableSlider(Qt.Orientation.Horizontal)
        self.audio_slider.setRange(0, 0)
        self.audio_slider.sliderPressed.connect(lambda: setattr(self, "_seeking", True))
        self.audio_slider.sliderReleased.connect(self._on_slider_released)
        self.audio_slider.clicked_value.connect(self.reader.seek_ms)
        self.time_total_lbl = QLabel("0:00")
        self.time_total_lbl.setObjectName("mutedLabel")

        vol_lbl = QLabel("Vol:")
        vol_lbl.setObjectName("mutedLabel")
        self.vol_slider = QSlider(Qt.Orientation.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(int(self.settings.data.get("volume", 100)))
        self.vol_slider.setFixedWidth(72)
        self.vol_slider.valueChanged.connect(self._on_volume_changed)

        prog_row.addWidget(self.time_elapsed_lbl)
        prog_row.addWidget(self.audio_slider, stretch=1)
        prog_row.addWidget(self.time_total_lbl)
        prog_row.addSpacing(8)
        prog_row.addWidget(vol_lbl)
        prog_row.addWidget(self.vol_slider)
        outer.addLayout(prog_row)

        # Row 2: Compact Transport + Constrained Voice Pickers + Speed + Badge (fits 1366px!)
        lay = QHBoxLayout()
        lay.setSpacing(6)

        self.btn_read_page = QPushButton("▶ Read Page")
        self.btn_read_page.setObjectName("primaryBtn")
        self.btn_read_page.setToolTip("Read current page aloud (F5)")
        self.btn_read_page.clicked.connect(self.read_page)

        self.btn_read_all = QPushButton("Read All")
        self.btn_read_all.setToolTip("Read continuously from this page to the end, auto-OCR'ing scanned pages (Shift+F5)")
        self.btn_read_all.clicked.connect(self.read_from_here)

        self.btn_prev = QPushButton("⏮ Prev")
        self.btn_prev.setToolTip("Previous line (Alt+Left)")
        self.btn_prev.clicked.connect(self.reader.skip_prev)

        self.btn_pause = QPushButton("Pause")
        self.btn_pause.setToolTip("Pause / Resume (Space)")
        self.btn_pause.clicked.connect(self.reader.pause_resume)

        self.btn_next = QPushButton("Next ⏭")
        self.btn_next.setToolTip("Skip to next line (Alt+Right)")
        self.btn_next.clicked.connect(self.reader.skip_next)

        self.btn_stop = QPushButton("Stop")
        self.btn_stop.setToolTip("Stop reading (Esc)")
        self.btn_stop.clicked.connect(self.stop_reading)

        lbl_bn = QLabel("BN:")
        lbl_bn.setObjectName("mutedLabel")
        self.bn_combo = QComboBox()
        self.bn_combo.setMinimumWidth(205)
        self.bn_combo.setMaximumWidth(260)
        self.bn_combo.view().setMinimumWidth(270)
        self.bn_combo.addItems(BN_VOICES)
        self.bn_combo.currentTextChanged.connect(self._on_bn_voice_changed)

        lbl_en = QLabel("EN:")
        lbl_en.setObjectName("mutedLabel")
        self.en_combo = QComboBox()
        self.en_combo.setMinimumWidth(215)
        self.en_combo.setMaximumWidth(270)
        self.en_combo.view().setMinimumWidth(285)
        self.en_combo.addItems(EN_VOICES)
        self.en_combo.currentTextChanged.connect(self._on_en_voice_changed)

        lbl_spd = QLabel("Speed:")
        lbl_spd.setObjectName("mutedLabel")
        self.rate_combo = QComboBox()
        self.rate_combo.setFixedWidth(68)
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
        lay.addSpacing(4)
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

    # ---------------- Settings & State Sync ----------------
    def _apply_saved_settings(self) -> None:
        bn = self.settings.data.get("bn_voice")
        if bn in BN_VOICES:
            self.bn_combo.setCurrentText(bn)
        en = self.settings.data.get("en_voice")
        if en in EN_VOICES:
            self.en_combo.setCurrentText(en)
        spd = self.settings.data.get("speed")
        if spd in SPEED_MAP:
            self.rate_combo.setCurrentText(spd)
        theme = self.settings.data.get("reading_theme")
        if theme in ("Original", "Warm Sepia", "Night Mode"):
            self.theme_combo.setCurrentText(theme)
        vol = int(self.settings.data.get("volume", 100))
        self.vol_slider.setValue(vol)
        self.reader.set_volume(vol)
        self.sidebar.setVisible(self.act_sidebar.isChecked())

    def _restore_window_geometry(self) -> None:
        saved = self.settings.data.get("window_geometry", "")
        if saved:
            try:
                if self.restoreGeometry(QByteArray(base64.b64decode(saved))):
                    return
            except Exception:
                pass
        screen = QGuiApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            w = min(1240, max(960, avail.width() - 60))
            h = min(820, max(640, avail.height() - 60))
            self.resize(w, h)
        else:
            self.resize(1200, 760)

    def _sync_action_states(self) -> None:
        has_doc = bool(self.pdf.doc)
        is_active = self.reader.active
        for act in (
            self.act_save,
            self.act_save_as,
            self.act_close_tab,
            self.act_close_all,
            self.act_props,
            self.act_find,
            self.act_find_tb,
            self.act_copy_page,
            self.act_rot_r,
            self.act_rot_l,
            self.act_del_page,
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_zoom_100,
            self.act_fit_width,
            self.act_fit_page,
            self.act_zin_tb,
            self.act_zout_tb,
            self.act_fit_tb,
            self.act_fitp_tb,
            self.act_prev_pg,
            self.act_next_pg,
            self.act_ocr_page,
            self.act_ocr_doc,
            self.act_searchable_pdf,
            self.act_export_mp3,
            self.act_export_txt,
            self.act_pdf_imgs,
            self.act_read_page,
            self.act_read_all,
        ):
            act.setEnabled(has_doc)
        can_u = has_doc and self.pdf.can_undo
        self.act_undo.setEnabled(can_u)
        self.act_undo_tb.setEnabled(can_u)
        self.page_spin.setEnabled(has_doc)
        self.btn_read_page.setEnabled(has_doc)
        self.btn_read_all.setEnabled(has_doc)

        for w in (self.btn_prev, self.btn_pause, self.btn_next, self.btn_stop, self.audio_slider):
            w.setEnabled(is_active)
        for act in (self.act_prev_line, self.act_next_line, self.act_pause_menu, self.act_stop_menu):
            act.setEnabled(is_active)

    def _on_volume_changed(self, val: int) -> None:
        self.reader.set_volume(val)
        self.settings.data["volume"] = val
        self.settings.save()

    def _on_bn_voice_changed(self, text: str) -> None:
        if text in BN_VOICES:
            self.reader.set_voices(bn_voice=BN_VOICES[text])
            self.settings.data["bn_voice"] = text
            self.settings.save()

    def _on_en_voice_changed(self, text: str) -> None:
        if text in EN_VOICES:
            self.reader.set_voices(en_voice=EN_VOICES[text])
            self.settings.data["en_voice"] = text
            self.settings.save()

    def _on_speed_changed(self, text: str) -> None:
        if text in SPEED_MAP:
            rate_str, mult = SPEED_MAP[text]
            self.reader.set_speed(rate_str, mult)
            self.settings.data["speed"] = text
            self.settings.save()

    @staticmethod
    def _fmt_ms(ms: int) -> str:
        s = max(0, ms // 1000)
        return f"{s // 60}:{s % 60:02d}"

    def _on_audio_progress(self, pos_ms: int, dur_ms: int) -> None:
        if dur_ms > 0:
            if self.audio_slider.maximum() != dur_ms:
                self.audio_slider.setRange(0, dur_ms)
            if not self._seeking:
                self.audio_slider.setValue(pos_ms)
            self.time_elapsed_lbl.setText(self._fmt_ms(pos_ms))
            self.time_total_lbl.setText(self._fmt_ms(dur_ms))
        else:
            if self.audio_slider.maximum() != 0:
                self.audio_slider.setRange(0, 0)
            self.time_elapsed_lbl.setText("0:00")
            self.time_total_lbl.setText("0:00")

    def _on_slider_released(self) -> None:
        self._seeking = False
        self.reader.seek_ms(self.audio_slider.value())

    def _on_reader_state(self, state: str) -> None:
        if state == "paused":
            self.btn_pause.setText("▶ Resume")
            self.voice_badge.setText("Paused")
        elif state == "playing":
            self.btn_pause.setText("Pause")
        elif state == "loading":
            self.btn_pause.setText("Pause")
            self.voice_badge.setText("Preparing Voice...")
        else:
            self._seeking = False
            self.btn_pause.setText("Pause")
            self.voice_badge.setText("Idle")
        self._sync_action_states()

    def _on_reader_error(self, msg: str) -> None:
        self._continuous_read = False
        self._set_highlight(None)
        QMessageBox.warning(self, "Read Aloud", msg)

    # ---------------- Background Thread Helper ----------------
    def _track_thread(self, th: QThread) -> None:
        self._live_threads.add(th)
        th.finished.connect(lambda t=th: self._release_thread(t))

    def _release_thread(self, th: QThread) -> None:
        self._live_threads.discard(th)
        th.deleteLater()

    def _run_background_task(
        self, title: str, initial_label: str, fn, on_done, indeterminate: bool = False
    ) -> None:
        cancel_lbl = None if indeterminate else "Cancel"
        prog = QProgressDialog(initial_label, cancel_lbl, 0, 0 if indeterminate else 100, self)
        prog.setWindowTitle(title)
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setAutoClose(False)
        prog.setAutoReset(False)
        prog.setMinimumDuration(0)
        prog.show()

        worker = TaskWorker(fn, self)
        self._track_thread(worker)
        state = {"done": False}

        def close_prog() -> None:
            if state["done"]:
                return
            state["done"] = True
            try:
                prog.canceled.disconnect(worker.cancel)
            except (TypeError, RuntimeError):
                pass
            prog.hide()
            prog.close()
            prog.deleteLater()

        def on_prog(done: int, total: int, label: str) -> None:
            if state["done"] or prog.wasCanceled():
                return
            if total > 0:
                prog.setMaximum(total)
                prog.setValue(min(done, total))
            if label:
                prog.setLabelText(label)

        def on_ok(res) -> None:
            close_prog()
            on_done(res)

        def on_cancel() -> None:
            close_prog()
            self.statusBar().showMessage(f"{title} cancelled.", 4000)

        def on_err(msg: str) -> None:
            close_prog()
            QMessageBox.critical(self, f"{title} Failed", msg)

        if not indeterminate:
            prog.canceled.connect(worker.cancel)
        worker.progress.connect(on_prog)
        worker.succeeded.connect(on_ok)
        worker.cancelled.connect(on_cancel)
        worker.failed.connect(on_err)
        worker.start()

    # ---------------- File & Multi-Tab Operations ----------------
    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            exts = (".pdf", ".docx", ".doc", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp")
            if any(u.toLocalFile().lower().endswith(exts) for u in e.mimeData().urls()):
                e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        pdfs, imgs, docs = [], [], []
        for u in e.mimeData().urls():
            p = u.toLocalFile()
            low = p.lower()
            if low.endswith(".pdf"):
                pdfs.append(p)
            elif low.endswith((".docx", ".doc")):
                docs.append(p)
            elif low.endswith((".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp")):
                imgs.append(p)
        for p in pdfs:
            self.load_pdf(p)
        if docs:
            self._convert_word_path(docs[0])
        if imgs:
            self._convert_images_paths(imgs)

    def _save_active_session_state(self) -> None:
        if 0 <= self._active_idx < len(self.sessions):
            sess = self.sessions[self._active_idx]
            sess.page_no = self.page_no
            sess.zoom = self.zoom
            sess.render_cache = self._render_cache
            if sess.pdf.path:
                self.settings.save_position(sess.pdf.path, self.page_no, self.zoom)

    def _sync_doc_structure(self) -> None:
        """Refresh page counters, thumbnails, outline, and search after page structure changes."""
        if not self.pdf.doc:
            return
        self.page_no = max(0, min(self.page_no, self.pdf.page_count - 1))
        self.page_spin.blockSignals(True)
        self.page_spin.setMaximum(max(self.pdf.page_count, 1))
        self.page_spin.setValue(self.page_no + 1)
        self.page_spin.blockSignals(False)
        self.page_lbl.setText(f" / {self.pdf.page_count} ")
        self._search_hits = []
        self._search_idx = -1
        self.search_count_lbl.setText("")
        self._populate_thumbnails()
        self._populate_outline()
        self.render()
        self._title()
        self._sync_action_states()

    def _activate_tab(self, idx: int) -> None:
        if not (0 <= idx < len(self.sessions)):
            self._active_idx = -1
            self.pdf = PdfDocument()
            self.page_no = 0
            self._render_cache = OrderedDict()
            self.view.pixmap = None
            self.view.highlight = self.view.hover = None
            self.view.search_rects = []
            self.view.active_search_rect = None
            self._thumb_timer.stop()
            self.thumbs.clear()
            self.outline_tree.clear()
            self.page_spin.blockSignals(True)
            self.page_spin.setMaximum(1)
            self.page_spin.setValue(1)
            self.page_spin.blockSignals(False)
            self.page_lbl.setText(" / 0 ")
            self.zoom_lbl.setText(" — ")
            self._hide_search_bar()
            self._refresh_recent_list()
            self._refresh_recent_menu()
            self.stack.setCurrentIndex(0)
            self._title()
            self._sync_action_states()
            return

        self._active_idx = idx
        sess = self.sessions[idx]
        self.pdf = sess.pdf
        self.page_no = sess.page_no
        self.zoom = sess.zoom
        self._render_cache = sess.render_cache
        self.stack.setCurrentIndex(1)
        self.view.highlight = self.view.hover = None
        self._sync_doc_structure()
        self._maybe_auto_ocr(self.page_no, lookahead=True)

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

    def _tab_context_menu(self, pos) -> None:
        idx = self.tab_bar.tabAt(pos)
        if not (0 <= idx < len(self.sessions)):
            return
        sess = self.sessions[idx]
        menu = QMenu(self)
        menu.addAction("Close Tab", lambda: self.close_tab(idx))
        if len(self.sessions) > 1:
            menu.addAction("Close Other Tabs", lambda: self._close_other_tabs(idx))
        if sess.pdf.path:
            menu.addSeparator()
            menu.addAction("Open Containing Folder", lambda: self._reveal_in_explorer(sess.pdf.path))
            menu.addAction("Copy File Path", lambda: QApplication.clipboard().setText(sess.pdf.path))
        menu.exec(self.tab_bar.mapToGlobal(pos))

    def _close_other_tabs(self, keep_idx: int) -> None:
        keep_sess = self.sessions[keep_idx]
        for i in range(len(self.sessions) - 1, -1, -1):
            if self.sessions[i] is not keep_sess:
                if not self.close_tab(i):
                    break

    @staticmethod
    def _reveal_in_explorer(path: str) -> None:
        if os.path.exists(path):
            subprocess.Popen(["explorer", "/select,", os.path.abspath(path)])

    def open_file(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open PDF(s)", self.settings.last_dir(), "PDF Files (*.pdf)"
        )
        for path in paths:
            self.load_pdf(path)

    def load_pdf(self, path: str) -> None:
        if not os.path.isfile(path):
            QMessageBox.warning(self, "File Not Found", f"File does not exist:\n{path}")
            return
        norm = _norm(path)
        for i, sess in enumerate(self.sessions):
            if sess.pdf.path and _norm(sess.pdf.path) == norm:
                self.tab_bar.setCurrentIndex(i)
                return

        doc = PdfDocument()
        password: str | None = None
        pw_attempt = 0
        while True:
            try:
                doc.open(path, password=password)
                break
            except PasswordRequiredError:
                prompt = (
                    f"Incorrect password for '{Path(path).name}'.\nPlease try again:"
                    if pw_attempt > 0
                    else f"'{Path(path).name}' is password-protected.\nEnter password:"
                )
                pw, ok = QInputDialog.getText(
                    self, "Password Required", prompt, QLineEdit.EchoMode.Password
                )
                if not ok:
                    return
                password = pw
                pw_attempt += 1
            except Exception as e:
                QMessageBox.critical(self, "Open Failed", f"Could not open file:\n{e}")
                return

        self._save_active_session_state()
        self.stop_reading()
        last_page, last_zoom = self.settings.get_position(path)
        last_page = max(0, min(last_page, max(doc.page_count - 1, 0)))
        self.settings.record_open(path)
        self._refresh_recent_menu()

        sess = TabSession(pdf=doc, page_no=last_page, zoom=last_zoom)
        self.sessions.append(sess)
        idx = len(self.sessions) - 1

        self.tab_bar.blockSignals(True)
        self.tab_bar.addTab(Path(path).name)
        self.tab_bar.setTabToolTip(idx, os.path.abspath(path))
        self.tab_bar.setCurrentIndex(idx)
        self.tab_bar.blockSignals(False)
        self._activate_tab(idx)

    def _prompt_save_if_modified(self, sess: TabSession) -> bool:
        """Ask Save / Don't Save / Cancel. Returns True if safe to proceed closing."""
        if not sess.pdf.modified:
            return True
        name = Path(sess.pdf.path).name if sess.pdf.path else "Untitled"
        box = QMessageBox(self)
        box.setWindowTitle("Unsaved Changes")
        box.setText(f"'{name}' has unsaved edits. Save before closing?")
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        ans = box.exec()
        if ans == QMessageBox.StandardButton.Cancel:
            return False
        if ans == QMessageBox.StandardButton.Save:
            try:
                if sess.pdf.path:
                    self._cancel_ocr_for_path(_norm(sess.pdf.path), wait_ms=1500)
                    sess.pdf.save(sess.pdf.path)
                    # Refresh tab label even if this was an inactive tab
                    if sess in self.sessions:
                        s_idx = self.sessions.index(sess)
                        self.tab_bar.setTabText(s_idx, Path(sess.pdf.path).name)
                else:
                    return False
            except Exception as e:
                QMessageBox.critical(self, "Save Failed", f"Could not save '{name}':\n{e}")
                return False
        return True

    def close_current_tab(self) -> None:
        if self._active_idx >= 0:
            self.close_tab(self._active_idx)

    def _cancel_ocr_for_path(self, norm_path: str, wait_ms: int = 0) -> None:
        cancelled: list[OcrWorker] = []
        for key, worker in list(self._ocr_workers.items()):
            if key[0] == norm_path:
                worker.cancel()
                self._ocr_workers.pop(key, None)
                cancelled.append(worker)
        if self._pending_read_after_ocr and self._pending_read_after_ocr[0] == norm_path:
            self._pending_read_after_ocr = None
        if wait_ms > 0:
            for w in cancelled:
                w.wait(wait_ms)
        self._update_ocr_badge()

    def _cleanup_ocr_key(self, key: tuple[str, int, int], worker: OcrWorker) -> None:
        if self._ocr_workers.get(key) is worker:
            self._ocr_workers.pop(key, None)
            self._update_ocr_badge()

    def close_tab(self, idx: int) -> bool:
        if not (0 <= idx < len(self.sessions)):
            return True
        sess = self.sessions[idx]
        was_active = idx == self._active_idx
        if was_active and self.reader.active:
            self.reader.pause_resume() if not self.reader._paused else None
        if not self._prompt_save_if_modified(sess):
            self._title()
            return False

        if was_active:
            self._save_active_session_state()
            self.stop_reading()

        if sess.pdf.path:
            self._cancel_ocr_for_path(_norm(sess.pdf.path))
        sess.pdf.close()
        self.sessions.pop(idx)

        self.tab_bar.blockSignals(True)
        self.tab_bar.removeTab(idx)
        new_idx = self.tab_bar.currentIndex() if self.sessions else -1
        self.tab_bar.blockSignals(False)

        if was_active:
            self._activate_tab(new_idx)
        else:
            # Inactive tab closed: adjust active index WITHOUT disrupting live reading/search!
            if idx < self._active_idx:
                self._active_idx -= 1
            self.tab_bar.blockSignals(True)
            self.tab_bar.setCurrentIndex(self._active_idx)
            self.tab_bar.blockSignals(False)

        self.statusBar().showMessage("Closed PDF tab.", 2500)
        return True

    def close_all_tabs(self) -> None:
        while self.sessions:
            if not self.close_tab(len(self.sessions) - 1):
                break

    def save_file(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        self._cancel_ocr_for_path(_norm(self.pdf.path), wait_ms=1500)
        try:
            self.pdf.save(self.pdf.path)
            self._title()
            self.statusBar().showMessage("Saved successfully.", 3000)
        except Exception as e:
            ans = QMessageBox.warning(
                self,
                "Save Failed",
                f"Could not save directly to '{Path(self.pdf.path).name}':\n{e}\n\n"
                "Would you like to Save As a new file?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self.save_as()

    def save_as(self) -> None:
        if not self.pdf.doc:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save PDF As", self.pdf.path or self.settings.last_dir(), "PDF Files (*.pdf)"
        )
        if not path:
            return
        norm_dst = _norm(path)
        for i, s in enumerate(self.sessions):
            if i != self._active_idx and s.pdf.path and _norm(s.pdf.path) == norm_dst:
                QMessageBox.warning(
                    self,
                    "File Open in Another Tab",
                    "That file is already open in another tab. Close it first or choose a different name.",
                )
                return
        old_norm = _norm(self.pdf.path) if self.pdf.path else None
        if old_norm:
            self._cancel_ocr_for_path(old_norm, wait_ms=1500)
        try:
            self.pdf.save(path)
        except Exception as e:
            QMessageBox.critical(self, "Save As Failed", f"Could not save PDF:\n{e}")
            return
        if 0 <= self._active_idx < len(self.sessions):
            self.sessions[self._active_idx].doc_gen += 1
            self.tab_bar.setTabToolTip(self._active_idx, os.path.abspath(path))
        self.settings.record_open(path)
        self.settings.save_position(path, self.page_no, self.zoom)
        self._refresh_recent_menu()
        self._title()
        self.statusBar().showMessage(f"Saved to {Path(path).name}", 3000)

    def undo(self) -> None:
        if self.pdf.doc and self.pdf.undo():
            self.stop_reading()
            if self.pdf.path:
                self._cancel_ocr_for_path(_norm(self.pdf.path))
            if 0 <= self._active_idx < len(self.sessions):
                self.sessions[self._active_idx].doc_gen += 1
            self._render_cache.clear()
            self._sync_doc_structure()

    def _title(self) -> None:
        name = Path(self.pdf.path).name if self.pdf.path else ""
        mark = "• " if self.pdf.modified else ""
        if 0 <= self._active_idx < self.tab_bar.count() and name:
            self.tab_bar.setTabText(self._active_idx, f"{mark}{name}")
        self.setWindowTitle(f"{mark}{name} — BanglaPDF Studio" if name else "BanglaPDF Studio")

    def closeEvent(self, e) -> None:
        for sess in list(self.sessions):
            if not self._prompt_save_if_modified(sess):
                self._title()
                e.ignore()
                return

        self._thumb_timer.stop()
        self._pos_save_timer.stop()
        self._save_active_session_state()
        try:
            self.settings.data["window_geometry"] = base64.b64encode(
                bytes(self.saveGeometry())
            ).decode("ascii")
            self.settings.save()
        except Exception:
            pass

        # 1. Cancel all background workers in parallel first
        for worker in list(self._ocr_workers.values()):
            worker.cancel()
        self._ocr_workers.clear()
        live = list(self._live_threads)
        for th in live:
            if hasattr(th, "cancel"):
                th.cancel()
            try:
                th.disconnect()
            except Exception:
                pass

        # 2. Wait briefly; detach any still-running thread into module reaper so Qt never aborts!
        for th in live:
            if not th.wait(2000):
                th.setParent(None)
                _DETACHED_THREADS.add(th)
                th.finished.connect(lambda t=th: (_DETACHED_THREADS.discard(t), t.deleteLater()))

        self.reader.close()
        for s in self.sessions:
            s.pdf.close()
        e.accept()

    # ---------------- Thumbnails, Outline, Search & Reading Themes ----------------
    def _toggle_sidebar(self) -> None:
        vis = self.act_sidebar.isChecked()
        self.sidebar.setVisible(vis)
        self.settings.data["sidebar_visible"] = vis
        self.settings.save()

    def _toggle_fullscreen(self) -> None:
        if self.act_fullscreen.isChecked():
            self.showFullScreen()
        else:
            self.showNormal()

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
        self._last_search_query = ""
        self.search_count_lbl.setText("")
        self._sync_search_highlights()

    def _on_search_enter(self) -> None:
        q = self.search_input.text().strip()
        if q and q == self._last_search_query and self._search_hits:
            self._step_search(1)
        else:
            self._run_search()

    def _run_search(self) -> None:
        q = self.search_input.text().strip()
        self._last_search_query = q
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
        self._scroll_to_rect(rect)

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
        """Ultra-fast 256-entry uint8 LUT filter (20x faster than float32 math)."""
        if theme == "Original" or img.isNull() or img.width() <= 0 or img.height() <= 0:
            return img
        rgb = img.convertToFormat(QImage.Format.Format_RGB888)
        w, h, bpl = rgb.width(), rgb.height(), rgb.bytesPerLine()
        buf = rgb.bits()
        if len(buf) < h * bpl:
            return img
        arr = np.frombuffer(buf, dtype=np.uint8, count=h * bpl).reshape((h, bpl))
        pix = arr[:, : w * 3].reshape((h, w, 3))
        out = np.empty_like(pix)
        if theme == "Warm Sepia":
            out[:, :, 0] = _SEPIA_R[pix[:, :, 0]]
            out[:, :, 1] = _SEPIA_G[pix[:, :, 1]]
            out[:, :, 2] = _SEPIA_B[pix[:, :, 2]]
        elif theme == "Night Mode":
            out[:] = _NIGHT_LUT[pix]
        else:
            return img
        return QImage(out.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()

    def _populate_thumbnails(self) -> None:
        self._thumb_timer.stop()
        self.thumbs.blockSignals(True)
        self.thumbs.clear()
        if self.pdf.doc:
            for i in range(self.pdf.page_count):
                item = QListWidgetItem(f"Page {i + 1}")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setSizeHint(QSize(144, 178))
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
        dpr = max(1.0, float(self.devicePixelRatioF()))
        end = min(self._thumb_next + 4, self.pdf.page_count)
        for i in range(self._thumb_next, end):
            try:
                pix = self.pdf.render_thumbnail(i, max_width=112, dpr=dpr)
                img = QImage(
                    pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
                ).copy()
                pm = QPixmap.fromImage(img)
                pm.setDevicePixelRatio(dpr)
                item = self.thumbs.item(i)
                if item is not None:
                    item.setIcon(QIcon(pm))
            except Exception as e:
                log.warning("Thumbnail render skipped for page %d: %s", i + 1, e)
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
        menu.addAction("Delete Page...", lambda: self._delete_page(row))
        menu.exec(self.thumbs.mapToGlobal(pos))

    def _rotate_page(self, page_no: int, delta: int) -> None:
        self.stop_reading()
        if self.pdf.path:
            self._cancel_ocr_for_path(_norm(self.pdf.path))
        self.pdf.rotate_page(page_no, delta)
        if 0 <= self._active_idx < len(self.sessions):
            self.sessions[self._active_idx].doc_gen += 1
        self._render_cache.clear()
        self._sync_doc_structure()

    def rotate_current(self, delta: int = 90) -> None:
        if self.pdf.doc:
            self._rotate_page(self.page_no, delta)

    def _delete_page(self, page_no: int) -> None:
        ans = QMessageBox.question(
            self,
            "Delete Page",
            f"Delete Page {page_no + 1}? (You can still press Ctrl+Z to undo.)",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self.stop_reading()
        if self.pdf.path:
            self._cancel_ocr_for_path(_norm(self.pdf.path))
        try:
            self.pdf.delete_page(page_no)
        except Exception as e:
            QMessageBox.warning(self, "Cannot Delete Page", str(e))
            return
        if 0 <= self._active_idx < len(self.sessions):
            self.sessions[self._active_idx].doc_gen += 1
        self._render_cache.clear()
        self._sync_doc_structure()

    def delete_current_page(self) -> None:
        if self.pdf.doc:
            self._delete_page(self.page_no)

    def render(self) -> None:
        if not self.pdf.doc:
            return
        dpr = max(1.0, float(self.devicePixelRatioF()))
        dpr_key = int(round(dpr * 100))
        key = (self.page_no, int(round(self.zoom * 100)), self.reading_theme, dpr_key)
        pm = self._render_cache.get(key)
        if pm is not None:
            self._render_cache.move_to_end(key)
        else:
            pix = self.pdf.render(self.page_no, self.zoom, dpr=dpr)
            img = QImage(
                pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
            ).copy()
            img = self._apply_theme_filter(img, self.reading_theme)
            pm = QPixmap.fromImage(img)
            pm.setDevicePixelRatio(dpr)
            self._render_cache[key] = pm
            while len(self._render_cache) > _MAX_RENDER_CACHE:
                self._render_cache.popitem(last=False)
        # Compute exact rendered zoom (handles _MAX_RENDER_DIM clamping with zero coordinate drift!)
        page_w = max(self.pdf.doc[self.page_no].rect.width, 1.0)
        actual_zoom = pm.deviceIndependentSize().width() / page_w
        self.view.set_pixmap(pm, actual_zoom)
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
        self.scroll.verticalScrollBar().setValue(0)
        self._pos_save_timer.start()
        self._maybe_auto_ocr(n, lookahead=True)

    def set_zoom(self, z: float) -> None:
        if not self.pdf.doc:
            return
        new_z = max(0.35, min(z, 4.5))
        if abs(new_z - self.zoom) < 0.005:
            return
        vb = self.scroll.verticalScrollBar()
        hb = self.scroll.horizontalScrollBar()
        v_frac = vb.value() / max(vb.maximum(), 1)
        h_frac = hb.value() / max(hb.maximum(), 1)
        self.zoom = new_z
        self.render()
        vb.setValue(int(round(v_frac * vb.maximum())))
        hb.setValue(int(round(h_frac * hb.maximum())))
        self._pos_save_timer.start()

    def fit_width(self) -> None:
        if not self.pdf.doc:
            return
        avail = max(self.scroll.viewport().width() - 40, 260)
        page_w = self.pdf.doc[self.page_no].rect.width
        self.set_zoom(avail / max(page_w, 1))

    def fit_page(self) -> None:
        if not self.pdf.doc:
            return
        avail_w = max(self.scroll.viewport().width() - 40, 260)
        avail_h = max(self.scroll.viewport().height() - 40, 260)
        pr = self.pdf.doc[self.page_no].rect
        self.set_zoom(min(avail_w / max(pr.width, 1), avail_h / max(pr.height, 1)))

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        for m, a in self.mode_actions.items():
            a.setChecked(m == mode)
        self.view.setCursor(
            Qt.CursorShape.IBeamCursor if mode != "read" else Qt.CursorShape.ArrowCursor
        )
        tips = {
            "read": "Read Mode — click any paragraph to start reading aloud, or right-click for options.",
            "edit": "Edit Text Mode — click any paragraph (including OCR text) to edit.",
            "add": "Add Text Mode — click anywhere on the page to add Bengali or English text.",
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

    def _scroll_to_rect(self, rect: pymupdf.Rect) -> None:
        """Scroll smoothly to keep the TOP of `rect` visible without jarring horizontal jumps."""
        vb = self.scroll.verticalScrollBar()
        vp_h = self.scroll.viewport().height()
        z = self.view.zoom
        top_px = int(rect.y0 * z)
        bot_px = int(rect.y1 * z)
        cur_top = vb.value()
        cur_bot = cur_top + vp_h
        if top_px < cur_top + 40 or bot_px > cur_bot - 40:
            target_y = max(0, top_px - int(vp_h * 0.25))
            vb.setValue(min(vb.maximum(), target_y))

    # ---------------- Automatic & Manual OCR ----------------
    def _toggle_auto_ocr(self) -> None:
        self.auto_ocr_enabled = self.act_auto_ocr.isChecked()
        self.settings.data["auto_ocr"] = self.auto_ocr_enabled
        self.settings.save()
        self.statusBar().showMessage(
            f"Auto-OCR {'enabled' if self.auto_ocr_enabled else 'disabled'}.", 3000
        )

    def _toggle_smart_skip(self) -> None:
        self.smart_skip_enabled = self.act_smart_skip.isChecked()
        self.reader.skip_urls = self.smart_skip_enabled
        self.settings.data["smart_skip"] = self.smart_skip_enabled
        self.settings.save()
        self.statusBar().showMessage(
            f"Smart Skip (headers, footers & URLs) {'enabled' if self.smart_skip_enabled else 'disabled'}.",
            3000,
        )

    def _update_ocr_badge(self) -> None:
        active_n = len(self._ocr_workers)
        if active_n > 0:
            self.ocr_badge.setText(f"OCR running ({active_n})")
            self.ocr_badge.setVisible(True)
        else:
            self.ocr_badge.setVisible(False)

    def _maybe_auto_ocr(self, page_no: int, lookahead: bool = False) -> None:
        if not self.auto_ocr_enabled or not self.pdf.doc or not (0 <= page_no < self.pdf.page_count):
            return
        if self.pdf.has_ocr(page_no) or not ocr_engine.is_ocr_available():
            return
        page = self.pdf.doc[page_no]
        raw = self.pdf.raw_blocks(page_no)
        needed, reason = ocr_engine.detect_ocr_need(page, raw)
        if needed:
            self._start_ocr(page_no, reason, force=False)
        elif lookahead and page_no + 1 < self.pdf.page_count:
            # Look ahead at most 1 page (prevents runaway OCR on 200-page books)
            self._maybe_auto_ocr(page_no + 1, lookahead=False)

    def run_ocr_current_page(self) -> None:
        if self.pdf.doc:
            self._start_ocr(self.page_no, "Manual OCR", force=True)

    def _start_ocr(self, page_no: int, reason: str, force: bool = False) -> None:
        if not self.pdf.doc or not self.pdf.path or not (0 <= self._active_idx < len(self.sessions)):
            return
        if not ocr_engine.is_ocr_available():
            if force:
                QMessageBox.warning(
                    self,
                    "Tesseract OCR Not Found",
                    "Tesseract OCR with Bengali + English traineddata is required.\n"
                    "Install via: winget install UB-Mannheim.TesseractOCR",
                )
            return
        sess = self.sessions[self._active_idx]
        norm_p = _norm(self.pdf.path)
        key = (norm_p, sess.doc_gen, page_no)
        if key in self._ocr_workers:
            return
        if not force and self.pdf.has_ocr(page_no):
            return

        worker = OcrWorker(
            self.pdf.path, sess.doc_gen, page_no, reason, password=self.pdf.password, parent=self
        )
        self._track_thread(worker)
        worker.finished_ocr.connect(self._on_ocr_done)
        worker.failed_ocr.connect(self._on_ocr_failed)
        worker.finished.connect(lambda k=key, w=worker: self._cleanup_ocr_key(k, w))
        self._ocr_workers[key] = worker
        self._update_ocr_badge()
        self.statusBar().showMessage(
            f"Running Bengali + English OCR on page {page_no + 1} ({reason})..."
        )
        worker.start()

    def _on_ocr_done(
        self, norm_path: str, doc_gen: int, page_no: int, blocks: list, reason: str
    ) -> None:
        key = (norm_path, doc_gen, page_no)
        self._ocr_workers.pop(key, None)
        self._update_ocr_badge()

        target_sess = next(
            (s for s in self.sessions if s.pdf.path and _norm(s.pdf.path) == norm_path and s.doc_gen == doc_gen),
            None,
        )
        if not target_sess or not target_sess.pdf.doc or page_no >= target_sess.pdf.page_count:
            return
        target_sess.pdf.set_ocr_blocks(page_no, blocks)

        if self.pdf is target_sess.pdf:
            self.statusBar().showMessage(
                f"OCR complete on page {page_no + 1}: {len(blocks)} text blocks extracted.", 4500
            )
            if self._pending_read_after_ocr and self._pending_read_after_ocr[:3] == key:
                cont = self._pending_read_after_ocr[3]
                self._pending_read_after_ocr = None
                if page_no == self.page_no:
                    self._begin_page_speech(page_no, continuous=cont)
            # Silently pre-OCR strictly the NEXT 1 page (bounded lookahead, never runaway!)
            if page_no == self.page_no and page_no + 1 < self.pdf.page_count:
                self._maybe_auto_ocr(page_no + 1, lookahead=False)

    def _on_ocr_failed(self, norm_path: str, doc_gen: int, page_no: int, err: str) -> None:
        key = (norm_path, doc_gen, page_no)
        self._ocr_workers.pop(key, None)
        self._update_ocr_badge()
        if self._pending_read_after_ocr and self._pending_read_after_ocr[:3] == key:
            self._pending_read_after_ocr = None
        if self.pdf.path and _norm(self.pdf.path) == norm_path:
            self.statusBar().showMessage(f"OCR failed on page {page_no + 1}: {err}", 6000)

    def run_ocr_all_pages(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        if not ocr_engine.is_ocr_available():
            QMessageBox.warning(self, "OCR Unavailable", "Tesseract OCR is not installed.")
            return
        pdf_path = self.pdf.path
        pdf_pw = self.pdf.password
        sess = self.sessions[self._active_idx]
        doc_gen = sess.doc_gen

        def job(report, cancel_ev):
            results: dict[int, list] = {}
            with pymupdf.open(pdf_path) as d:
                if d.needs_pass and pdf_pw:
                    d.authenticate(pdf_pw)
                total = d.page_count
                for i in range(total):
                    if not report(i, total, f"Running Bengali + English OCR on page {i + 1} of {total}..."):
                        raise InterruptedError()
                    results[i] = ocr_engine.ocr_page(d[i], cancel_event=cancel_ev)
            return results

        def done(results: dict[int, list]) -> None:
            if sess.doc_gen == doc_gen and sess.pdf.doc:
                for pno, blks in results.items():
                    if pno < sess.pdf.page_count:
                        sess.pdf.set_ocr_blocks(pno, blks)
                self.statusBar().showMessage(f"OCR completed on all {len(results)} pages.", 5000)

        self._run_background_task("Document OCR", "Starting Bengali + English OCR...", job, done)

    # ---------------- Editing & Clipboard ----------------
    def copy_current_page_text(self) -> None:
        if not self.pdf.doc:
            return
        txt = self.pdf.page_text(self.page_no).strip()
        if not txt:
            self.statusBar().showMessage("No text on this page to copy (run OCR Page first).", 4000)
            return
        QApplication.clipboard().setText(txt)
        self.statusBar().showMessage(f"Copied page {self.page_no + 1} text ({len(txt)} chars).", 3000)

    def _on_right_click(self, x: float, y: float, global_pos) -> None:
        if not self.pdf.doc:
            return
        blk = self.pdf.block_at(self.page_no, x, y)
        menu = QMenu(self)
        if blk:
            menu.addAction("▶ Read from Here", lambda: self.read_from_block(blk, continuous=False))
            menu.addAction(
                "▶ Read from Here (Continuously to End)",
                lambda: self.read_from_block(blk, continuous=True),
            )
            menu.addSeparator()
            menu.addAction("Edit This Text", lambda: self._edit_block(blk))
            menu.addAction("Copy Block Text", lambda: QApplication.clipboard().setText(blk.text))
            menu.addAction("Copy Entire Page Text", self.copy_current_page_text)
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
                    "No text block here. Click 'OCR Page' if this is a scanned document.", 3500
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
            QMessageBox.warning(self, "Edit Failed", str(e))
            return
        self._render_cache.clear()
        self.render()
        self._title()
        self._sync_action_states()

    # ---------------- Continuous OCR-Aware Read Aloud ----------------
    def _chunks_for_page(self, page_no: int, start_y: float | None = None):
        items = []
        page_h = self.pdf.doc[page_no].rect.height if self.pdf.doc else 0
        top_margin = page_h * 0.055
        bot_margin = page_h * 0.945
        for blk in self.pdf.blocks(page_no):
            if start_y is not None and blk.rect.y1 < start_y:
                continue
            if self.smart_skip_enabled and start_y is None and page_h > 0:
                is_margin = blk.rect.y1 <= top_margin or blk.rect.y0 >= bot_margin
                if is_margin and len(blk.text.strip()) < 75:
                    continue
            items.append((blk.text, (page_no, blk.rect)))
        return items

    def _begin_page_speech(
        self, page_no: int, continuous: bool, start_y: float | None = None
    ) -> None:
        if not self.pdf.doc or not self.pdf.path or not (0 <= self._active_idx < len(self.sessions)):
            return
        self._continuous_read = continuous
        sess = self.sessions[self._active_idx]
        norm_p = _norm(self.pdf.path)

        cur_pg = page_no
        cur_y = start_y
        while cur_pg < self.pdf.page_count:
            self._reading_page_no = cur_pg
            if cur_pg != self.page_no:
                self.goto(cur_pg)
            key = (norm_p, sess.doc_gen, cur_pg)
            if key in self._ocr_workers:
                self._pending_read_after_ocr = (*key, continuous)
                self.statusBar().showMessage(f"Waiting for OCR on page {cur_pg + 1}, then reading...")
                return

            items = self._chunks_for_page(cur_pg, start_y=cur_y)
            cur_y = None  # Only applies to the starting page
            if not items and ocr_engine.is_ocr_available() and not self.pdf.has_ocr(cur_pg):
                # Only auto-force OCR if page genuinely needs OCR (not a digital page with only a skipped header)
                needed, _ = ocr_engine.detect_ocr_need(self.pdf.doc[cur_pg], self.pdf.raw_blocks(cur_pg))
                if needed:
                    self._pending_read_after_ocr = (*key, continuous)
                    self._start_ocr(cur_pg, "Auto-OCR for Read Aloud", force=True)
                    return

            if items:
                if continuous and cur_pg + 1 < self.pdf.page_count:
                    self._maybe_auto_ocr(cur_pg + 1, lookahead=False)
                self.statusBar().showMessage("Synthesizing natural neural voice...")
                if self.reader.speak(items):
                    return

            if not continuous:
                break
            cur_pg += 1

        self._continuous_read = False
        self.voice_badge.setText("Idle")
        QMessageBox.information(
            self,
            "No Readable Text",
            "No speakable text was found on this page.\nClick 'OCR Page' if this is a scanned document.",
        )

    def read_page(self) -> None:
        if self.pdf.doc:
            self._begin_page_speech(self.page_no, continuous=False)

    def read_from_here(self) -> None:
        if self.pdf.doc:
            self._begin_page_speech(self.page_no, continuous=True)

    def read_from_block(self, blk, continuous: bool = False) -> None:
        if not continuous and self.reader.seek_to_tag_if_loaded((self.page_no, blk.rect)):
            return
        self._begin_page_speech(self.page_no, continuous=continuous, start_y=blk.rect.y0)

    def read_from_point(self, x: float, y: float) -> None:
        blk = self.pdf.block_at(self.page_no, x, y)
        if blk:
            self.read_from_block(blk, continuous=False)

    def stop_reading(self) -> None:
        self._continuous_read = False
        self._seeking = False
        self._pending_read_after_ocr = None
        self.reader.stop()
        self._set_highlight(None)

    def _on_read_finished(self) -> None:
        self._set_highlight(None)
        if self._continuous_read and self.pdf.doc and self._reading_page_no + 1 < self.pdf.page_count:
            next_pg = self._reading_page_no + 1
            self._begin_page_speech(next_pg, continuous=True)
            return
        self._continuous_read = False
        self.voice_badge.setText("Finished")
        self.statusBar().showMessage("Finished reading.", 3000)

    def _on_chunk(self, tag, voice: str) -> None:
        page_no, rect = tag
        self._reading_page_no = page_no
        if page_no != self.page_no:
            self.goto(page_no)
        self._set_highlight(rect)
        short_voice = voice.split("-")[-1].replace("Neural", "") if voice else "Voice"
        self.voice_badge.setText(f"Speaking · {short_voice}")
        self.statusBar().showMessage(f"Reading aloud · {short_voice} (Page {page_no + 1})")
        if rect is not None:
            self._scroll_to_rect(rect)

    # ---------------- Non-Blocking PDF & Audio Utility Suite ----------------
    def _is_path_open_in_tab(self, dst: str) -> bool:
        n = _norm(dst)
        return any(s.pdf.path and _norm(s.pdf.path) == n for s in self.sessions)

    def _reject_if_open_dst(self, dst: str) -> bool:
        if self._is_path_open_in_tab(dst):
            QMessageBox.warning(
                self,
                "File Currently Open",
                "Cannot overwrite a PDF that is currently open in a tab.\n"
                "Please choose a different output filename or close that tab first.",
            )
            return True
        return False
    def tool_export_mp3(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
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

        bn_v, en_v, rate, skip_u = (
            self.reader.bn_voice,
            self.reader.en_voice,
            self.reader.rate,
            self.smart_skip_enabled,
        )

        def job(report, cancel_ev):
            return export_items_to_mp3(
                items,
                dst,
                bn_v,
                en_v,
                rate,
                skip_urls=skip_u,
                progress_cb=lambda i, t: report(i, t, f"Synthesizing audio segment {i + 1} of {t}..."),
                cancel_event=cancel_ev,
            )

        def done(segs: int) -> None:
            ans = QMessageBox.question(
                self,
                "MP3 Export Complete",
                f"Exported {segs} audio segment(s) cleanly to:\n{dst}\n\nOpen folder in Explorer?",
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._reveal_in_explorer(dst)

        self._run_background_task("Export Audio (MP3)", "Preparing audiobook segments...", job, done)

    def tool_export_text(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        scope, ok = QInputDialog.getItem(
            self,
            "Export Extracted / OCR Text",
            "Choose pages to export as UTF-8 text:",
            ["Current Page Only", "Entire Document (All Pages)"],
            1,
            False,
        )
        if not ok:
            return
        dst, _ = QFileDialog.getSaveFileName(
            self,
            "Save Extracted Text",
            str(Path(self.pdf.path).with_suffix(".txt")),
            "Text Files (*.txt)",
        )
        if not dst:
            return
        pages = [self.page_no] if scope.startswith("Current") else None
        try:
            count = pdf_tools.export_text(self.pdf, dst, pages)
        except Exception as e:
            QMessageBox.critical(self, "Export Text Failed", str(e))
            return
        self.statusBar().showMessage(f"Exported {count} page(s) to {Path(dst).name}", 4000)
        if (
            QMessageBox.question(self, "Text Export Complete", f"Saved UTF-8 text to:\n{dst}\n\nShow in Explorer?")
            == QMessageBox.StandardButton.Yes
        ):
            self._reveal_in_explorer(dst)

    def tool_pdf_to_images(self) -> None:
        src = self.pdf.path
        pw = self.pdf.password
        if not src:
            src, _ = QFileDialog.getOpenFileName(self, "Select PDF", self.settings.last_dir(), "PDF Files (*.pdf)")
            if not src:
                return
            pw = None
        out_dir = QFileDialog.getExistingDirectory(self, "Select Output Folder for Images", str(Path(src).parent))
        if not out_dir:
            return
        fmt, ok = QInputDialog.getItem(self, "Image Format", "Choose output format:", ["PNG (Lossless)", "JPG (Smaller)"], 0, False)
        if not ok:
            return
        ext = "jpg" if fmt.startswith("JPG") else "png"

        def job(report, cancel_ev):
            return pdf_tools.pdf_to_images(
                src, out_dir, dpi=180, fmt=ext, password=pw, progress_cb=report, cancel_event=cancel_ev
            )

        def done(count: int) -> None:
            if (
                QMessageBox.question(
                    self, "Export Complete", f"Saved {count} image(s) to:\n{out_dir}\n\nOpen folder?"
                )
                == QMessageBox.StandardButton.Yes
            ):
                subprocess.Popen(["explorer", os.path.abspath(out_dir)])

        self._run_background_task("PDF to Images", "Rendering PDF pages...", job, done)

    def tool_bake_searchable_pdf(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        if not ocr_engine.is_ocr_available():
            QMessageBox.warning(self, "OCR Unavailable", "Tesseract OCR is not installed.")
            return
        src = self.pdf.path
        pw = self.pdf.password
        dst, _ = QFileDialog.getSaveFileName(
            self,
            "Save Searchable PDF",
            str(Path(src).with_name(f"{Path(src).stem}_searchable.pdf")),
            "PDF Files (*.pdf)",
        )
        if not dst or self._reject_if_open_dst(dst):
            return

        def job(report, cancel_ev):
            return pdf_tools.bake_searchable_pdf(
                src, dst, password=pw, progress_cb=report, cancel_event=cancel_ev
            )

        def done(pages: int) -> None:
            if (
                QMessageBox.question(
                    self,
                    "Searchable PDF Created",
                    f"Converted {pages} page(s) with embedded Bengali + English OCR text:\n{dst}\n\nOpen it now?",
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.load_pdf(dst)

        self._run_background_task("Make Searchable PDF", "Embedding OCR text layer...", job, done)

    def _convert_word_path(self, src: str) -> None:
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save Converted PDF", str(Path(src).with_suffix(".pdf")), "PDF Files (*.pdf)"
        )
        if not dst:
            return

        def job(_report, _cancel_ev):
            return pdf_tools.word_to_pdf(src, dst)

        def done(out_path: str) -> None:
            if (
                QMessageBox.question(
                    self, "Conversion Complete", f"Saved to:\n{out_path}\n\nOpen it now?"
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.load_pdf(out_path)

        self._run_background_task(
            "Word to PDF", f"Converting '{Path(src).name}' to PDF...", job, done, indeterminate=True
        )

    def tool_word_to_pdf(self) -> None:
        src, _ = QFileDialog.getOpenFileName(
            self, "Select Word Document", self.settings.last_dir(), "Word Documents (*.docx *.doc)"
        )
        if src:
            self.settings.set_last_dir(src)
            self._convert_word_path(src)

    def tool_merge_pdfs(self) -> None:
        open_paths = [s.pdf.path for s in self.sessions if s.pdf.path]
        dlg = MergeDialog(self, start_dir=self.settings.last_dir(), open_paths=open_paths)
        if not dlg.exec():
            return
        paths = dlg.selected_paths()
        if len(paths) < 2:
            QMessageBox.warning(self, "Merge PDFs", "Please add at least two PDF files.")
            return
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save Merged PDF", str(Path(paths[0]).with_name("merged.pdf")), "PDF Files (*.pdf)"
        )
        if not dst or self._reject_if_open_dst(dst):
            return

        def job(_report, _cancel_ev):
            return pdf_tools.merge_pdfs(paths, dst)

        def done(count: int) -> None:
            if (
                QMessageBox.question(
                    self,
                    "Merge Complete",
                    f"Merged {len(paths)} PDFs ({count} pages) into:\n{dst}\n\nOpen it now?",
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.load_pdf(dst)

        self._run_background_task("Merge PDFs", "Merging PDF documents...", job, done, indeterminate=True)

    def tool_extract_pages(self) -> None:
        src = self.pdf.path
        pw = self.pdf.password
        if not src:
            src, _ = QFileDialog.getOpenFileName(
                self, "Select PDF to Split", self.settings.last_dir(), "PDF Files (*.pdf)"
            )
            if not src:
                return
            pw = None
        try:
            with pymupdf.open(src) as d:
                if d.needs_pass and (not pw or not d.authenticate(pw)):
                    QMessageBox.warning(self, "Password Protected", "Open this PDF with its password first before splitting.")
                    return
                total = d.page_count
        except Exception as e:
            QMessageBox.critical(self, "Open Failed", f"Could not inspect PDF:\n{e}")
            return

        spec, ok = QInputDialog.getText(
            self,
            "Split / Extract Pages",
            f"Enter pages to extract (1–{total}, e.g. 1-3, 5, 7-end):",
            text=f"1-{min(total, 2)}",
        )
        if not ok or not spec.strip():
            return
        dst, _ = QFileDialog.getSaveFileName(
            self,
            "Save Extracted PDF",
            str(Path(src).with_name(f"{Path(src).stem}_extracted.pdf")),
            "PDF Files (*.pdf)",
        )
        if not dst or self._reject_if_open_dst(dst):
            return

        def job(_report, _cancel_ev):
            return pdf_tools.extract_pages(src, spec, dst, password=pw)

        def done(count: int) -> None:
            if (
                QMessageBox.question(
                    self, "Extract Complete", f"Extracted {count} page(s) to:\n{dst}\n\nOpen it now?"
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.load_pdf(dst)

        self._run_background_task("Extract Pages", "Extracting selected pages...", job, done, indeterminate=True)

    def _convert_images_paths(self, imgs: list[str]) -> None:
        dst, _ = QFileDialog.getSaveFileName(
            self, "Save PDF", str(Path(imgs[0]).with_suffix(".pdf")), "PDF Files (*.pdf)"
        )
        if not dst:
            return

        def job(_report, _cancel_ev):
            return pdf_tools.images_to_pdf(imgs, dst, fit_a4=True)

        def done(count: int) -> None:
            if (
                QMessageBox.question(
                    self, "PDF Created", f"Combined {count} image(s) into:\n{dst}\n\nOpen it now?"
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.load_pdf(dst)

        self._run_background_task("Images to PDF", "Building PDF from images...", job, done, indeterminate=True)

    def tool_images_to_pdf(self) -> None:
        imgs, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Images",
            self.settings.last_dir(),
            "Images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp *.jfif *.gif)",
        )
        if imgs:
            self.settings.set_last_dir(imgs[0])
            self._convert_images_paths(imgs)

    def tool_compress_pdf(self) -> None:
        src = self.pdf.path
        pw = self.pdf.password
        if not src:
            src, _ = QFileDialog.getOpenFileName(
                self, "Select PDF to Compress", self.settings.last_dir(), "PDF Files (*.pdf)"
            )
            if not src:
                return
            pw = None
        preset, ok = QInputDialog.getItem(
            self,
            "Compression Level",
            "Select compression preset:",
            [
                "Balanced (150 DPI images — Recommended)",
                "Maximum Compression (110 DPI — Smallest file)",
                "Lossless (Structure & font cleanup only)",
            ],
            0,
            False,
        )
        if not ok:
            return
        mode = "balanced" if preset.startswith("Balanced") else ("small" if preset.startswith("Max") else "lossless")

        dst, _ = QFileDialog.getSaveFileName(
            self,
            "Save Compressed PDF",
            str(Path(src).with_name(f"{Path(src).stem}_compressed.pdf")),
            "PDF Files (*.pdf)",
        )
        if not dst or self._reject_if_open_dst(dst):
            return

        def job(_report, _cancel_ev):
            return pdf_tools.compress_pdf(src, dst, mode=mode, password=pw)

        def done(sizes: tuple[int, int]) -> None:
            before, after = sizes
            pct = (1.0 - after / max(before, 1)) * 100.0
            delta_str = f"{pct:.1f}% smaller" if pct >= 0 else f"{abs(pct):.1f}% larger (already compressed)"
            ans = QMessageBox.question(
                self,
                "Compression Complete",
                f"Original: {before / 1024:.1f} KB\n"
                f"Compressed: {after / 1024:.1f} KB ({delta_str})\n\n"
                f"Saved to:\n{dst}\n\nOpen folder in Explorer?",
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._reveal_in_explorer(dst)

        self._run_background_task("Compress PDF", "Compressing PDF...", job, done, indeterminate=True)

    # ---------------- Info & Help Dialogs ----------------
    def show_doc_properties(self) -> None:
        if not self.pdf.doc or not self.pdf.path:
            return
        meta = self.pdf.metadata()
        size_kb = os.path.getsize(self.pdf.path) / 1024.0 if os.path.isfile(self.pdf.path) else 0.0
        pr = self.pdf.doc[self.page_no].rect
        lines = [
            f"File: {Path(self.pdf.path).name}",
            f"Path: {self.pdf.path}",
            f"Size: {size_kb:.1f} KB  |  Pages: {self.pdf.page_count}",
            f"Current Page Size: {pr.width:.0f} × {pr.height:.0f} pt",
            f"Title: {meta.get('title') or '—'}",
            f"Author: {meta.get('author') or '—'}",
            f"Producer: {meta.get('producer') or '—'}",
            f"OCR Cached Pages: {len(self.pdf.ocr_cache)}",
        ]
        QMessageBox.information(self, "Document Properties", "\n".join(lines))

    def show_shortcuts_dialog(self) -> None:
        text = (
            "File & Tabs\n"
            "  Ctrl+O           Open PDF(s) in new tabs\n"
            "  Ctrl+S           Save   |   Ctrl+Shift+S   Save As\n"
            "  Ctrl+W           Close current PDF tab\n"
            "  Ctrl+Z           Undo edit\n\n"
            "Navigation & View\n"
            "  PgUp / PgDown    Previous / Next page\n"
            "  Ctrl+Wheel       Smooth zoom in / out\n"
            "  Middle-Drag      Pan zoomed page\n"
            "  Ctrl+0 / Ctrl+2  Fit Width / Fit Page\n"
            "  Ctrl+1           Actual Size (100%)\n"
            "  Ctrl+F           Search Bengali / English text\n"
            "  Ctrl+B / F11     Toggle Sidebar / Fullscreen\n\n"
            "Read Aloud & OCR\n"
            "  F5 / Shift+F5    Read Page / Read Continuously to End\n"
            "  Space            Pause / Resume\n"
            "  Alt+Left / Right Previous / Next line (0ms skip)\n"
            "  Esc              Close Search or Stop Reading\n"
            "  Right-Click      Read from Here / Edit / Copy\n"
            "  Ctrl+Shift+O     Run Bengali + English OCR on page"
        )
        QMessageBox.information(self, "Keyboard Shortcuts", text)

    def show_about_dialog(self) -> None:
        QMessageBox.information(
            self,
            "About BanglaPDF Studio",
            "BanglaPDF Studio v1.0\n\n"
            "Modern Bengali & English PDF Reader, Editor, Automatic Tesseract OCR,\n"
            "Gapless Neural Voice Studio, and PDF Utility Suite.",
        )

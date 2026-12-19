"""Polished dark studio stylesheet for BanglaPDF Studio (complete state coverage)."""

STUDIO_QSS = """
QMainWindow, QDialog, QMessageBox {
    background-color: #0f1117;
    color: #e2e8f0;
    font-family: "Segoe UI", "Nirmala UI", sans-serif;
    font-size: 13px;
}

QToolTip {
    background-color: #1e2433;
    color: #f8fafc;
    border: 1px solid #3b4661;
    border-radius: 5px;
    padding: 5px 8px;
    font-size: 12px;
}

/* Menu bar */
QMenuBar {
    background-color: #13161f;
    color: #cbd5e1;
    border-bottom: 1px solid #232838;
    padding: 3px 8px;
}
QMenuBar::item {
    padding: 5px 10px;
    border-radius: 5px;
    background: transparent;
}
QMenuBar::item:selected {
    background-color: #232838;
    color: #ffffff;
}
QMenuBar::item:disabled {
    color: #475569;
}
QMenu {
    background-color: #181c27;
    color: #e2e8f0;
    border: 1px solid #2b3245;
    border-radius: 8px;
    padding: 5px;
}
QMenu::item {
    padding: 7px 26px 7px 14px;
    border-radius: 5px;
}
QMenu::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
QMenu::item:disabled {
    color: #475569;
    background: transparent;
}
QMenu::separator {
    height: 1px;
    background: #2b3245;
    margin: 4px 8px;
}

/* Top toolbar */
QToolBar {
    background-color: #161922;
    border: none;
    border-bottom: 1px solid #232838;
    spacing: 4px;
    padding: 5px 10px;
}
QToolBar::separator {
    background-color: #2b3245;
    width: 1px;
    margin: 4px 6px;
}
QToolButton {
    background-color: transparent;
    color: #e2e8f0;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 5px 9px;
    font-weight: 500;
}
QToolButton:hover {
    background-color: #232838;
    border-color: #333b52;
}
QToolButton:pressed {
    background-color: #1e2433;
}
QToolButton:checked {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
}
QToolButton:disabled {
    color: #475569;
    background: transparent;
    border-color: transparent;
}
QToolButton::menu-indicator {
    image: none;
}

/* Buttons */
QPushButton {
    background-color: #1e2330;
    color: #e2e8f0;
    border: 1px solid #2f374b;
    border-radius: 7px;
    padding: 5px 12px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #283044;
    border-color: #424d69;
}
QPushButton:pressed {
    background-color: #1a1f2c;
}
QPushButton:disabled {
    background-color: #141721;
    border-color: #1f2433;
    color: #475569;
}
QPushButton#primaryBtn {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#primaryBtn:hover {
    background-color: #3b82f6;
}
QPushButton#primaryBtn:pressed {
    background-color: #1d4ed8;
}
QPushButton#primaryBtn:disabled {
    background-color: #1e293b;
    border-color: #263449;
    color: #64748b;
}
QPushButton#dangerBtn {
    background-color: #7f1d1d;
    border-color: #991b1b;
    color: #fecaca;
}
QPushButton#dangerBtn:hover {
    background-color: #991b1b;
}

/* Inputs & dropdowns */
QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit, QPlainTextEdit {
    background-color: #131722;
    color: #f1f5f9;
    border: 1px solid #2d3548;
    border-radius: 6px;
    padding: 4px 7px;
    selection-background-color: #2563eb;
}
QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover, QLineEdit:hover, QPlainTextEdit:hover {
    border-color: #475569;
}
QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus, QPlainTextEdit:focus {
    border-color: #3b82f6;
}
QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QLineEdit:disabled {
    background-color: #10131c;
    border-color: #1f2433;
    color: #475569;
}
QComboBox::drop-down {
    border: none;
    width: 20px;
}
QComboBox QAbstractItemView {
    background-color: #181c27;
    color: #e2e8f0;
    border: 1px solid #2d3548;
    selection-background-color: #2563eb;
    outline: none;
}

QCheckBox {
    color: #e2e8f0;
    spacing: 6px;
}

QSplitter::handle {
    background-color: #1f2433;
    width: 2px;
}
QSplitter::handle:hover {
    background-color: #3b82f6;
}

/* Left Thumbnails Sidebar */
QListWidget#thumbList {
    background-color: #13161f;
    border: none;
    padding: 8px 6px;
    outline: none;
}
QListWidget#thumbList::item {
    color: #94a3b8;
    border: 2px solid transparent;
    border-radius: 8px;
    padding: 6px;
    margin: 4px 2px;
}
QListWidget#thumbList::item:hover {
    background-color: #1c2130;
    color: #e2e8f0;
}
QListWidget#thumbList::item:selected {
    background-color: #1e293b;
    border-color: #3b82f6;
    color: #ffffff;
}

/* Bottom Read-Aloud Studio Bar */
QFrame#audioBar {
    background-color: #161922;
    border-top: 1px solid #232838;
}
QLabel#badgePill {
    background-color: #1e293b;
    color: #93c5fd;
    border: 1px solid #2d3f5e;
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 500;
}
QLabel#ocrPill {
    background-color: #1f2937;
    color: #fcd34d;
    border: 1px solid #4b5563;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 500;
}
QLabel#mutedLabel {
    color: #94a3b8;
    font-size: 12px;
}

/* Welcome screen card */
QFrame#welcomeCard {
    background-color: #161922;
    border: 1px solid #252b3b;
    border-radius: 16px;
}
QLabel#welcomeTitle {
    color: #f8fafc;
    font-size: 24px;
    font-weight: 700;
}
QLabel#welcomeSub {
    color: #94a3b8;
    font-size: 13px;
}

/* Scroll area & scrollbars */
QScrollArea {
    background-color: #0b0d12;
    border: none;
}
QScrollBar:vertical {
    background: #11141c;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #2d3548;
    min-height: 28px;
    border-radius: 5px;
    margin: 2px;
}
QScrollBar::handle:vertical:hover {
    background: #475569;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #11141c;
    height: 10px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #2d3548;
    min-width: 28px;
    border-radius: 5px;
    margin: 2px;
}
QScrollBar::handle:horizontal:hover {
    background: #475569;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}

/* Progress dialog & bar */
QProgressDialog {
    background-color: #161922;
    color: #e2e8f0;
}
QProgressBar {
    background-color: #11141c;
    border: 1px solid #2d3548;
    border-radius: 5px;
    text-align: center;
    color: #e2e8f0;
    height: 16px;
}
QProgressBar::chunk {
    background-color: #2563eb;
    border-radius: 4px;
}

/* Status bar */
QStatusBar {
    background-color: #11141c;
    color: #94a3b8;
    border-top: 1px solid #1f2433;
    font-size: 12px;
}

/* Multi-PDF Tab Bar */
QFrame#tabStrip {
    background-color: #11141c;
    border-bottom: 1px solid #232838;
}
QTabBar#docTabs {
    background: transparent;
}
QTabBar#docTabs::tab {
    background-color: #161922;
    color: #94a3b8;
    border: 1px solid #232838;
    border-bottom: none;
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    padding: 6px 12px;
    margin-right: 4px;
    margin-top: 4px;
    max-width: 230px;
}
QTabBar#docTabs::tab:hover {
    background-color: #1e2330;
    color: #e2e8f0;
}
QTabBar#docTabs::tab:selected {
    background-color: #1f2937;
    color: #ffffff;
    border-color: #3b82f6;
    font-weight: 600;
}
QTabBar#docTabs::close-button {
    subcontrol-position: right;
    border-radius: 4px;
    padding: 2px;
}
QTabBar#docTabs::close-button:hover {
    background-color: #dc2626;
}

/* Search Bar */
QFrame#searchBar {
    background-color: #161922;
    border-bottom: 1px solid #2b3245;
}

/* Sidebar Tabs (Pages / Outline) */
QTabWidget#sideTabs::pane {
    border: none;
    border-right: 1px solid #232838;
    background-color: #13161f;
}
QTabWidget#sideTabs QTabBar::tab {
    background-color: #13161f;
    color: #94a3b8;
    padding: 7px 14px;
    border-bottom: 2px solid transparent;
    font-weight: 500;
}
QTabWidget#sideTabs QTabBar::tab:selected {
    color: #ffffff;
    border-bottom: 2px solid #3b82f6;
}
QTreeWidget#outlineTree {
    background-color: #13161f;
    color: #cbd5e1;
    border: none;
    padding: 6px;
}
QTreeWidget#outlineTree::item {
    padding: 5px 4px;
    border-radius: 4px;
}
QTreeWidget#outlineTree::item:hover {
    background-color: #1e2330;
}
QTreeWidget#outlineTree::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}

/* Audio Progress Scrubber Slider */
QSlider::groove:horizontal {
    height: 5px;
    background: #262d3f;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: #3b82f6;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #f8fafc;
    border: 2px solid #3b82f6;
    width: 12px;
    height: 12px;
    margin: -5px 0;
    border-radius: 7px;
}
QSlider:disabled::sub-page:horizontal {
    background: #334155;
}
QSlider:disabled::handle:horizontal {
    background: #475569;
    border-color: #334155;
}

/* Recent files list on Welcome Screen */
QListWidget#recentList {
    background-color: #11141c;
    border: 1px solid #252b3b;
    border-radius: 8px;
    padding: 4px;
    color: #cbd5e1;
}
QListWidget#recentList::item {
    padding: 6px 8px;
    border-radius: 5px;
}
QListWidget#recentList::item:hover {
    background-color: #1e2330;
    color: #ffffff;
}
"""

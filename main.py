"""BanglaPDF Studio launcher with crash logging, Windows taskbar ID, and multi-file CLI support."""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import traceback
from pathlib import Path

LOG_PATH = Path.home() / ".banglapdf_studio.log"


def _setup_logging() -> None:
    try:
        logging.basicConfig(
            filename=str(LOG_PATH),
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            encoding="utf-8",
        )
    except OSError:
        pass


def _show_fatal_error(title: str, details: str) -> None:
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        if QApplication.instance() is not None:
            QMessageBox.critical(None, title, details)
            return
    except Exception:
        pass
    # Native Win32 fallback when Qt isn't initialized (visible even under pythonw.exe!)
    try:
        ctypes.windll.user32.MessageBoxW(0, details, title, 0x10)
    except Exception:
        pass


_IN_EXCEPTHOOK = False


def _install_excepthooks() -> None:
    def _handle(exc_type, exc_value, exc_tb) -> None:
        global _IN_EXCEPTHOOK
        if issubclass(exc_type, KeyboardInterrupt):
            return
        tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logging.critical("Uncaught exception:\n%s", tb_str)
        if _IN_EXCEPTHOOK:
            return
        _IN_EXCEPTHOOK = True
        try:
            _show_fatal_error(
                "BanglaPDF Studio — Unexpected Error",
                f"An unexpected error occurred:\n\n{exc_value}\n\nDetails logged to:\n{LOG_PATH}",
            )
        finally:
            _IN_EXCEPTHOOK = False

    def _thread_handle(args: threading.ExceptHookArgs) -> None:
        tb_str = "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        )
        logging.error("Unhandled thread error:\n%s", tb_str)

    sys.excepthook = _handle
    threading.excepthook = _thread_handle


def _set_windows_app_id() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "BanglaPDFStudio.DesktopApp.1.0"
            )
        except Exception:
            pass


def main() -> None:
    _setup_logging()
    _install_excepthooks()
    _set_windows_app_id()

    try:
        from PySide6.QtWidgets import QApplication

        from app.icon import create_app_icon
        from app.main_window import MainWindow

        qt = QApplication(sys.argv)
        qt.setApplicationName("BanglaPDF Studio")
        qt.setOrganizationName("BanglaPDFStudio")
        qt.setWindowIcon(create_app_icon())

        win = MainWindow()
        win.show()

        for arg in sys.argv[1:]:
            if os.path.isfile(arg) and arg.lower().endswith(".pdf"):
                win.load_pdf(arg)

        sys.exit(qt.exec())
    except Exception as exc:
        tb_str = traceback.format_exc()
        logging.critical("Startup crash:\n%s", tb_str)
        _show_fatal_error(
            "BanglaPDF Studio — Startup Failed",
            f"Could not start BanglaPDF Studio:\n\n{exc}\n\nCrash log saved at:\n{LOG_PATH}",
        )
        sys.exit(1)


if __name__ == "__main__":
    main()

import sys

from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow


def main() -> None:
    qt = QApplication(sys.argv)
    qt.setApplicationName("BanglaPDF Studio")
    win = MainWindow()
    win.show()
    if len(sys.argv) > 1:
        win.load_pdf(sys.argv[1])
    sys.exit(qt.exec())


if __name__ == "__main__":
    main()

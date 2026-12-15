import sys, os, traceback
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer
from app.main_window import MainWindow

a = QApplication(sys.argv)
w = MainWindow()
w.pdf.open(sys.argv[1])
w.render()
log = []
w.reader.chunk_started.connect(lambda t: log.append(("chunk", t)))
w.reader.error.connect(lambda m: log.append(("error", m)))
w.reader.player.errorOccurred.connect(lambda e, s: log.append(("player", e, s)))
w.reader.player.mediaStatusChanged.connect(lambda s: log.append(("status", s)))
chunks = w._chunks_for_page(0)
print("chunks:", [c[0][:40] for c in chunks])
r = w.reader
orig = r._on_ready
print('active before', r.active)
w.read_page()
print('active after', r.active, 'session', r._session, 'pos', r._pos)
def report():
    for l in log: print(l)
    print("files:", os.listdir(w.reader._tmp), 'pending', r._files, 'active', r.active, 'state', r.player.playbackState())
    a.quit()
QTimer.singleShot(12000, report)
a.exec()

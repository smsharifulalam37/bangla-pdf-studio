"""Vector QIcon generator for BanglaPDF Studio (zero external image assets required)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap


def create_app_icon() -> QIcon:
    """Render a crisp multi-resolution studio icon (document + audio waveform)."""
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64, 128):
        pm = QPixmap(sz, sz)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Rounded dark-blue gradient tile
        grad = QLinearGradient(0, 0, sz, sz)
        grad.setColorAt(0.0, QColor("#2563eb"))
        grad.setColorAt(1.0, QColor("#1e3a8a"))
        pad = sz * 0.06
        r = sz * 0.22
        tile = QRectF(pad, pad, sz - 2 * pad, sz - 2 * pad)
        p.setBrush(grad)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(tile, r, r)

        # Stylized document page silhouette
        doc_w, doc_h = sz * 0.44, sz * 0.56
        dx, dy = sz * 0.19, sz * 0.22
        doc_rect = QRectF(dx, dy, doc_w, doc_h)
        p.setBrush(QColor("#f8fafc"))
        p.drawRoundedRect(doc_rect, sz * 0.06, sz * 0.06)

        # Crisp text lines inside page
        pen = QPen(QColor("#3b82f6"), max(1.0, sz * 0.055), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        for i, frac in enumerate((0.68, 0.52, 0.62)):
            ly = dy + doc_h * (0.30 + i * 0.22)
            p.drawLine(QPointF(dx + doc_w * 0.18, ly), QPointF(dx + doc_w * (0.18 + frac * 0.72), ly))

        # Audio wave arcs on right side
        wave_pen = QPen(QColor("#93c5fd"), max(1.2, sz * 0.06), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(wave_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        cx, cy = sz * 0.65, sz * 0.50
        for rad in (sz * 0.13, sz * 0.23):
            arc_rect = QRectF(cx - rad, cy - rad, rad * 2, rad * 2)
            path = QPainterPath()
            path.arcMoveTo(arc_rect, -42)
            path.arcTo(arc_rect, -42, 84)
            p.drawPath(path)

        p.end()
        icon.addPixmap(pm)
    return icon

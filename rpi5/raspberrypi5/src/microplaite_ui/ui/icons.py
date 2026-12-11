"""Line icons drawn with QPainter on a 24-unit grid (QtSvg is not installed on the Pi)."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

ICON_SIZE_PX = 24
SCALE = 2  # draw at 2x so the strokes stay sharp


def nav_icon(name: str, color: str) -> QIcon:
    return QIcon(line_pixmap(name, color))


def line_pixmap(name: str, color: str, size_px: int = ICON_SIZE_PX) -> QPixmap:
    pixmap = QPixmap(size_px * SCALE, size_px * SCALE)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(SCALE)
    painter = QPainter(pixmap)
    painter.scale(size_px / ICON_SIZE_PX, size_px / ICON_SIZE_PX)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawPath(_PATHS[name]())
    painter.end()
    return pixmap


def _overview() -> QPainterPath:
    path = QPainterPath()
    for x, y in ((4, 4), (13, 4), (4, 13), (13, 13)):
        path.addRect(x, y, 7, 7)
    return path


def _thermal() -> QPainterPath:
    path = QPainterPath(QPointF(14, 14.8))
    path.lineTo(14, 4)
    path.arcTo(QRectF(10, 2, 4, 4), 0, 180)
    path.lineTo(10, 14.8)
    path.arcTo(QRectF(8, 14, 8, 8), 122, 296)
    path.closeSubpath()
    return path


def _pump() -> QPainterPath:
    path = QPainterPath(QPointF(12, 3))
    path.cubicTo(12, 3, 18, 9.5, 18, 14)
    path.arcTo(QRectF(6, 8, 12, 12), 0, -180)
    path.cubicTo(6, 9.5, 12, 3, 12, 3)
    return path


def _camera() -> QPainterPath:
    path = QPainterPath(QPointF(4, 8))
    for x, y in ((7, 8), (9, 5), (15, 5), (17, 8), (20, 8), (20, 19), (4, 19)):
        path.lineTo(x, y)
    path.closeSubpath()
    path.addEllipse(QPointF(12, 13), 3.5, 3.5)
    return path


def _timelapse() -> QPainterPath:
    path = QPainterPath()
    path.addEllipse(QPointF(12, 12), 8, 8)
    path.moveTo(12, 8)
    path.lineTo(12, 12)
    path.lineTo(15, 14)
    return path


def _recipes() -> QPainterPath:
    path = QPainterPath()
    for y in (6, 12, 18):
        path.moveTo(9, y)
        path.lineTo(20, y)
        path.moveTo(4, y)
        path.lineTo(5, y)
    return path


def _alert() -> QPainterPath:
    path = QPainterPath(QPointF(12, 4))
    path.lineTo(2.5, 20)
    path.lineTo(21.5, 20)
    path.closeSubpath()
    path.moveTo(12, 10)
    path.lineTo(12, 14)
    path.moveTo(12, 17)
    path.lineTo(12.01, 17)
    return path


def _ok() -> QPainterPath:
    path = QPainterPath()
    path.addEllipse(QPointF(12, 12), 8, 8)
    path.moveTo(8.5, 12.5)
    path.lineTo(11, 15)
    path.lineTo(15.5, 10)
    return path


_PATHS = {
    "Alert": _alert,
    "Ok": _ok,
    "Overview": _overview,
    "Thermal": _thermal,
    "Pump": _pump,
    "Camera": _camera,
    "Timelapse": _timelapse,
    "Recipes": _recipes,
}

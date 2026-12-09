"""Сохранение размера и позиции окон между сессиями."""

from typing import Optional

from PyQt6.QtCore import QSettings, QRect
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QWidget

from translate_meows.config import (
    POPUP_ANCHOR_MARGIN,
    POPUP_HEIGHT,
    POPUP_WIDTH,
    SETTINGS_APP,
    SETTINGS_ORG,
)


# Сколько окна должно быть видно на каком-нибудь экране, чтобы позицию
# считать годной. Иначе (монитор отключён) — центр основного экрана.
_MIN_VISIBLE_W = 120
_MIN_VISIBLE_H = 60


def _visible_on_some_screen(rect: QRect) -> bool:
    for screen in QGuiApplication.screens():
        part = screen.availableGeometry().intersected(rect)
        if part.width() >= _MIN_VISIBLE_W and part.height() >= _MIN_VISIBLE_H:
            return True
    return False


def load_window_rect(key: str) -> Optional[QRect]:
    """Сохранённый прямоугольник окна (клиентская область) или None."""
    raw = QSettings(SETTINGS_ORG, SETTINGS_APP).value(key)
    if isinstance(raw, QRect) and raw.isValid() and not raw.isEmpty():
        return QRect(raw)
    return None


def save_window_rect(key: str, widget: QWidget) -> None:
    rect = widget.geometry()
    if rect.isEmpty():
        return
    store = QSettings(SETTINGS_ORG, SETTINGS_APP)
    store.setValue(key, rect)
    store.sync()


def apply_window_rect(widget: QWidget, rect: QRect) -> None:
    """Ставит окно в rect; если та область сейчас не видна — только размер,
    а окно в центр основного экрана."""
    width = max(rect.width(), widget.minimumWidth())
    height = max(rect.height(), widget.minimumHeight())
    if _visible_on_some_screen(rect):
        widget.setGeometry(rect.x(), rect.y(), width, height)
        return
    widget.resize(width, height)
    center_on_screen(widget)


def ensure_popup_on_screen(widget: QWidget) -> None:
    """Не даёт окну оказаться полностью за пределами доступной области экрана."""
    center = widget.frameGeometry().center()
    screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
    if screen is None:
        return

    available = screen.availableGeometry()
    geo = widget.frameGeometry()
    max_x = available.right() - geo.width() + 1
    max_y = available.bottom() - geo.height() + 1
    x = max(available.left(), min(geo.x(), max_x))
    y = max(available.top(), min(geo.y(), max_y))
    if x != geo.x() or y != geo.y():
        widget.move(x, y)


def place_popup_near_rect(
    widget: QWidget,
    anchor: QRect,
    *,
    margin: int = POPUP_ANCHOR_MARGIN,
) -> None:
    """Размещает popup рядом с выделенной на экране областью."""
    if anchor.isEmpty():
        center_popup_on_screen(widget)
        return

    screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
    if screen is None:
        return

    available = screen.availableGeometry()
    popup_w = widget.frameGeometry().width()
    popup_h = widget.frameGeometry().height()

    below_y = anchor.bottom() + margin + 1
    above_y = anchor.top() - popup_h - margin
    right_x = anchor.right() + margin + 1
    left_x = anchor.left() - popup_w - margin

    candidates = [
        (anchor.left(), below_y),
        (anchor.left(), above_y),
        (right_x, anchor.top()),
        (left_x, anchor.top()),
    ]

    for x, y in candidates:
        fits_x = available.left() <= x <= available.right() - popup_w + 1
        fits_y = available.top() <= y <= available.bottom() - popup_h + 1
        if fits_x and fits_y:
            widget.move(x, y)
            return

    x = max(available.left(), min(anchor.left(), available.right() - popup_w + 1))
    y = min(below_y, available.bottom() - popup_h + 1)
    y = max(available.top(), y)
    widget.move(x, y)


def center_popup_on_screen(widget: QWidget) -> None:
    """Размер по умолчанию и центр экрана."""
    widget.resize(POPUP_WIDTH, POPUP_HEIGHT)
    center_on_screen(widget)


def center_on_screen(widget: QWidget) -> None:
    """Центрирует окно на основном экране, не меняя размер."""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return

    available = screen.availableGeometry()
    frame = widget.frameGeometry()
    widget.move(
        available.x() + max(0, (available.width() - frame.width()) // 2),
        available.y() + max(0, (available.height() - frame.height()) // 2),
    )

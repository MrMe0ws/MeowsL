"""Фоновые переводы в пуле потоков: новый запрос не ждёт старый."""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal

from translate_meows.services.translator import (
    TranslationCancelled,
    friendly_error,
    resolve_direction,
    translate_text,
)


class TranslationRunner(QObject):
    """
    Каждый запрос — задача в пуле. Устаревшие (пользователь уже ввёл другой
    текст) прерываются при первой возможности и ничего не отдают в UI.
    Сигналы из рабочих потоков приходят в главный через QueuedConnection.
    """

    finished = pyqtSignal(str, int)
    error = pyqtSignal(str, int)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._shutdown_done = False
        self._latest_id = 0
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="meowsl-tr")

    def submit(
        self,
        text: str,
        request_id: int,
        source: Optional[str],
        target: Optional[str],
    ) -> None:
        if self._shutdown_done:
            return
        with self._lock:
            self._latest_id = max(self._latest_id, request_id)
        self._pool.submit(self._run, text, request_id, source, target)

    def _is_stale(self, request_id: int) -> bool:
        with self._lock:
            return self._shutdown_done or request_id < self._latest_id

    def _run(
        self,
        text: str,
        request_id: int,
        source: Optional[str],
        target: Optional[str],
    ) -> None:
        text = text.strip()
        if self._is_stale(request_id):
            return
        if not text:
            self._emit(self.finished, "", request_id)
            return
        try:
            resolved_source, resolved_target = resolve_direction(text, source, target)
            translated = translate_text(
                text,
                resolved_source,
                resolved_target,
                is_stale=lambda: self._is_stale(request_id),
            )
        except TranslationCancelled:
            return
        except Exception as exc:
            self._emit(self.error, friendly_error(exc), request_id)
            return
        self._emit(self.finished, translated or "", request_id)

    def _emit(self, signal, message: str, request_id: int) -> None:
        if self._is_stale(request_id):
            return
        try:
            signal.emit(message, request_id)
        except RuntimeError:
            pass  # объект уже удалён при выходе

    def shutdown(self, timeout_ms: int = 5000) -> None:
        if self._shutdown_done:
            return
        with self._lock:
            self._shutdown_done = True
        # Сетевые задачи сами увидят _shutdown_done; ждать их не нужно.
        self._pool.shutdown(wait=False, cancel_futures=True)

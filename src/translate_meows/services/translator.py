"""Перевод через несколько сервисов с резервированием.

Основной сервис спрашиваем первым. Если он не ответил за HEDGE_DELAY_S или
упал — параллельно спрашиваем следующий; берём первый удачный ответ.
Недавние переводы отдаём из кэша мгновенно.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable, Optional

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from translate_meows import settings as user_settings
from translate_meows.config import (
    DEEPL_FREE_URL,
    DEEPL_PRO_URL,
    GOOGLE_TRANSLATE_DICT_URL,
    GOOGLE_TRANSLATE_GTX_URL,
    GOOGLE_TRANSLATE_HEADERS,
    GOOGLE_TRANSLATE_MOBILE_URL,
    HEDGE_DELAY_S,
    MAX_TRANSLATE_CHARS,
    MYMEMORY_API_URL,
    MYMEMORY_LANG,
    MYMEMORY_MAX_CHARS,
    PROVIDER_CHOICES,
    PROVIDER_DEEPL,
    PROVIDER_GOOGLE,
    PROVIDER_GOOGLE_DICT,
    PROVIDER_GOOGLE_WEB,
    PROVIDER_MYMEMORY,
    PROVIDER_TIMEOUT_S,
    TRANSLATION_CACHE_SIZE,
)


class TranslationNotFound(Exception):
    """Сервис ответил, но перевода в ответе нет."""


class ProviderUnavailable(Exception):
    """Сервис не может обработать запрос (нет ключа, слишком длинный текст)."""

CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
LATIN_RE = re.compile(r"[a-zA-Z]")


def detect_language(text: str) -> str:
    """Определяет ru/en по доле кириллицы и латиницы (без внешнего API)."""
    cyrillic = len(CYRILLIC_RE.findall(text))
    latin = len(LATIN_RE.findall(text))
    if cyrillic > latin:
        return "ru"
    return "en"


def target_language(detected: str) -> str:
    """Определяет целевой язык: ru → en, en → ru, иначе → ru."""
    if detected == "ru":
        return "en"
    if detected == "en":
        return "ru"
    return "ru"


def resolve_direction(
    text: str,
    source: Optional[str] = None,
    target: Optional[str] = None,
) -> tuple[str, str]:
    """Возвращает пару (source, target) для перевода."""
    if source and target:
        return source, target
    detected = detect_language(text)
    return detected, target_language(detected)


def friendly_error(exc: Exception) -> str:
    """Преобразует исключение в понятное сообщение для пользователя."""
    message = str(exc).lower()
    if isinstance(exc, ProviderUnavailable):
        return str(exc)
    if "too many requests" in message or "429" in message:
        return "Слишком много запросов к переводчику. Подождите немного и повторите."
    if isinstance(exc, requests.Timeout) or "timed out" in message:
        return "Сервисы перевода не ответили вовремя. Попробуйте ещё раз."
    if isinstance(exc, TranslationNotFound):
        return "Сервис перевода не ответил. Попробуйте ещё раз через несколько секунд."
    if isinstance(exc, ValueError) and "длинный" in message:
        return str(exc)
    if any(
        token in message
        for token in (
            "connection",
            "network",
            "timeout",
            "internet",
            "resolve",
            "unreachable",
            "ssl",
            "refused",
        )
    ):
        return "Нет подключения к интернету. Проверьте сеть и попробуйте снова."
    return "Не удалось перевести текст. Попробуйте ещё раз."


def _looks_like_error_page(text: str) -> bool:
    lowered = text.lower()
    return "error 500" in lowered or "that's an error" in lowered or "thats an error" in lowered


# --- HTTP ------------------------------------------------------------------

_session_lock = threading.Lock()
_session: Optional[requests.Session] = None


def _http() -> requests.Session:
    """Общая сессия: keep-alive экономит TLS-рукопожатие на каждом переводе."""
    global _session
    with _session_lock:
        if _session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0)
            session.mount("https://", adapter)
            session.headers.update(GOOGLE_TRANSLATE_HEADERS)
            _session = session
        return _session


def _check_status(response: requests.Response) -> None:
    if response.status_code == 429:
        raise TranslationNotFound("too many requests")
    response.raise_for_status()


def _checked(translated: str, text: str) -> str:
    if not translated or not translated.strip() or _looks_like_error_page(translated):
        raise TranslationNotFound(text)
    return translated


# --- сервисы ----------------------------------------------------------------

def _translate_google(text: str, source: str, target: str) -> str:
    # POST: длинный текст в URL Google режет (414), в теле — нет.
    response = _http().post(
        GOOGLE_TRANSLATE_GTX_URL,
        params={"client": "gtx", "sl": source, "tl": target, "dt": "t"},
        data={"q": text},
        timeout=PROVIDER_TIMEOUT_S,
    )
    _check_status(response)
    payload = response.json()
    chunks = payload[0] if payload else None
    if not chunks:
        raise TranslationNotFound(text)
    return _checked("".join(part[0] for part in chunks if part and part[0]), text)


def _translate_google_dict(text: str, source: str, target: str) -> str:
    response = _http().post(
        GOOGLE_TRANSLATE_DICT_URL,
        params={"client": "dict-chrome-ex", "sl": source, "tl": target},
        data={"q": text},
        timeout=PROVIDER_TIMEOUT_S,
    )
    _check_status(response)
    payload = response.json()
    # ["перевод"] или [["перевод", "en"]] — формат зависит от sl=auto
    first = payload[0] if isinstance(payload, list) and payload else None
    if isinstance(first, list):
        first = first[0] if first else None
    return _checked(first if isinstance(first, str) else "", text)


def _translate_google_web(text: str, source: str, target: str) -> str:
    response = _http().get(
        GOOGLE_TRANSLATE_MOBILE_URL,
        params={"sl": source, "tl": target, "q": text},
        timeout=PROVIDER_TIMEOUT_S,
    )
    _check_status(response)
    element = BeautifulSoup(response.text, "html.parser").find(
        "div", class_="result-container"
    )
    if element is None:
        raise TranslationNotFound(text)
    return _checked(element.get_text(strip=True), text)


def _translate_mymemory(text: str, source: str, target: str) -> str:
    if len(text) > MYMEMORY_MAX_CHARS:
        raise ProviderUnavailable("MyMemory: текст длиннее 500 символов")
    response = _http().get(
        MYMEMORY_API_URL,
        params={
            "q": text,
            "langpair": (
                f"{MYMEMORY_LANG.get(source, source)}|{MYMEMORY_LANG.get(target, target)}"
            ),
        },
        timeout=PROVIDER_TIMEOUT_S,
    )
    _check_status(response)
    payload = response.json()
    if payload.get("quotaFinished"):
        raise TranslationNotFound("too many requests")
    data = payload.get("responseData") or {}
    return _checked(str(data.get("translatedText") or ""), text)


def _translate_deepl(text: str, source: str, target: str) -> str:
    key = user_settings.deepl_key()
    if not key:
        raise ProviderUnavailable("DeepL: не указан ключ API")
    url = DEEPL_FREE_URL if key.endswith(":fx") else DEEPL_PRO_URL
    target_code = "EN-US" if target == "en" else target.upper()
    response = _http().post(
        url,
        headers={"Authorization": f"DeepL-Auth-Key {key}"},
        data={"text": text, "source_lang": source.upper(), "target_lang": target_code},
        timeout=PROVIDER_TIMEOUT_S,
    )
    if response.status_code in (401, 403):
        raise ProviderUnavailable("DeepL: ключ не принят")
    if response.status_code == 456:
        raise TranslationNotFound("too many requests")
    _check_status(response)
    items = response.json().get("translations") or []
    return _checked("".join(item.get("text", "") for item in items), text)


_PROVIDERS: dict[str, Callable[[str, str, str], str]] = {
    PROVIDER_GOOGLE: _translate_google,
    PROVIDER_GOOGLE_DICT: _translate_google_dict,
    PROVIDER_DEEPL: _translate_deepl,
    PROVIDER_MYMEMORY: _translate_mymemory,
    PROVIDER_GOOGLE_WEB: _translate_google_web,
}

PROVIDER_LABELS = dict(PROVIDER_CHOICES)


def provider_order(primary: Optional[str] = None) -> list[str]:
    """Основной сервис первым, дальше остальные в порядке по умолчанию."""
    primary = primary or user_settings.provider()
    order = [name for name, _label in PROVIDER_CHOICES]
    if primary in order:
        order.remove(primary)
        order.insert(0, primary)
    if not user_settings.deepl_key():
        order = [name for name in order if name != PROVIDER_DEEPL]
    return order


# --- кэш --------------------------------------------------------------------

_cache: "OrderedDict[tuple[str, str, str], str]" = OrderedDict()
_cache_lock = threading.Lock()


def _cache_get(key: tuple[str, str, str]) -> Optional[str]:
    with _cache_lock:
        value = _cache.get(key)
        if value is not None:
            _cache.move_to_end(key)
        return value


def _cache_put(key: tuple[str, str, str], value: str) -> None:
    with _cache_lock:
        _cache[key] = value
        _cache.move_to_end(key)
        while len(_cache) > TRANSLATION_CACHE_SIZE:
            _cache.popitem(last=False)


# --- оркестрация ------------------------------------------------------------

# Отдельный пул для сетевых запросов: зависший сервис не блокирует остальные.
_provider_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="meowsl-net")


def translate_text(
    text: str,
    source: str,
    target: str,
    *,
    is_stale: Callable[[], bool] = lambda: False,
) -> str:
    """Переводит текст. Сервисы спрашиваются по очереди, но медленный не ждём:
    через HEDGE_DELAY_S параллельно стартует следующий, побеждает первый ответ.
    """
    if len(text) > MAX_TRANSLATE_CHARS:
        raise ValueError("Текст слишком длинный для перевода.")

    key = (text, source, target)
    cached = _cache_get(key)
    if cached is not None:
        return cached

    queue = provider_order()
    hedge = user_settings.hedge_enabled()
    pending: dict[Future, str] = {}
    last_error: Optional[Exception] = None

    def launch_next() -> None:
        if queue:
            name = queue.pop(0)
            pending[_provider_pool.submit(_PROVIDERS[name], text, source, target)] = name

    launch_next()
    while pending:
        if is_stale():
            raise TranslationCancelled()
        timeout = HEDGE_DELAY_S if (hedge and queue) else 0.25
        done, _ = wait(list(pending), timeout=timeout, return_when=FIRST_COMPLETED)
        if not done:
            if hedge and queue:
                launch_next()
            continue
        for future in done:
            pending.pop(future)
            try:
                translated = future.result()
            except Exception as exc:
                if last_error is None or not isinstance(exc, ProviderUnavailable):
                    last_error = exc
                launch_next()
                continue
            _cache_put(key, translated)
            return translated

    raise last_error or TranslationNotFound(text)


class TranslationCancelled(Exception):
    """Запрос устарел — пользователь уже ввёл другой текст."""


def probe_providers() -> list[tuple[str, Optional[int], str]]:
    """Проверка каждого сервиса: (id, мс или None, ошибка). Для настроек."""
    names = [name for name, _label in PROVIDER_CHOICES]
    futures = {
        name: _provider_pool.submit(_timed_probe, _PROVIDERS[name]) for name in names
    }
    return [(name, *futures[name].result()) for name in names]


def _timed_probe(func: Callable[[str, str, str], str]) -> tuple[Optional[int], str]:
    started = time.monotonic()
    try:
        func("Good morning", "en", "ru")
    except ProviderUnavailable as exc:
        return None, str(exc).split(": ", 1)[-1]
    except Exception as exc:
        return None, friendly_error(exc)
    return int((time.monotonic() - started) * 1000), ""

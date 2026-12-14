"""
ЗАЩИТА ОТ ЗАПИСИ В API (read-only guard)
========================================
Главное правило этого приложения: **наружу уходят только GET-запросы**.
Никаких PUT, POST, PATCH, DELETE в сторонний API — ни случайно, ни намеренно.

Слово «наружу» здесь буквальное: запрос к адресу самой машины (127.0.0.1,
::1, localhost) сетевым клиентом не считается — локальный сервер студ
и стенд контент-менеджера принимают правки именно таким POSTом. Исключение
касается только POST и только loopback-адреса; PUT/PATCH/DELETE блокируются
и там, а каждый локальный POST виден в журнале с пометкой «ЛОКАЛЬНО».

Единственное исключение внутри правила — точный адрес входа в CRM
(`POST …/v1/auth/password`), который пропускается только после явного
`allow_login_endpoint()`. Это проверка подлинности, а не изменение данных:
он ничего не записывает, но без него получить доступ к CRM-эндпоинтам в
принципе нельзя. Подробно — в блоке `_login_endpoints` ниже.

Это не договорённость «мы постараемся», а техническая блокировка на уровне
библиотек. Модуль подменяет точки входа `requests`, `aiohttp` и штатный
`http.client`: любой вызов с методом, которого нет в ALLOWED_METHODS, падает с
исключением `WriteRequestBlocked` ещё ДО открытия сокета. Сетевого запроса просто
не происходит. В `requests` закрываются оба реальных пути: `Session.request()`
(обычный) и `Session.send()` (обходной, через prepare_request) — патч на
уровне класса, поэтому порядок импортов не важен.

Слой `http.client` — самый нижний и потому самый важный: через
`HTTPConnection.request()` идут `urllib.request.urlopen` (именно так почта шлёт
уведомления в Telegram) и `urllib3`, то есть и `requests` тоже. Без него guard
обходился любым «сырым» вызовом.

Почему так, а не «просто не писать такой код»:
  • источники описываются JSON-файлами, их правит пользователь — там нельзя
    задать метод, но страховка нужна на случай будущих правок;
  • любая сторонняя библиотека, затянутая в проект, тоже проходит через
    requests/aiohttp и тоже окажется под блокировкой;
  • ошибка копипаста в коде превратится в понятное исключение с текстом,
    а не в тихую модификацию чужих данных.

Проверить, что защита реально работает:
    python -m redcat.tools.selftest_readonly

Дополнительно ведётся журнал всех исходящих запросов (метод, URL, HTTP-код,
время ответа) — его видно в приложении на вкладке «Журнал API». То есть
read-only не только обещан, но и доказуем постфактум.
"""

from __future__ import annotations

import http.client
import logging
import time

# Единственные методы, которые разрешено отправлять наружу.
# OPTIONS оставлен, потому что его иногда шлёт сам транспорт (CORS/preflight),
# и он по определению не меняет данные на сервере.
ALLOWED_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Методы, изменяющие данные. Перечислены явно, чтобы сообщение об ошибке было
# конкретным, а не «неизвестный метод».
WRITE_METHODS = frozenset({
    "POST", "PUT", "PATCH", "DELETE", "TRACE", "CONNECT",
    "COPY", "MOVE", "LOCK", "UNLOCK", "MKCOL", "PROPPATCH",
})

_audit_hook = None
_blocked_count = 0

# Хосты, к которым разрешены POST-запросы. Это НЕ Redcat API — это
# внешние сервисы, для которых POST — нормальный способ работы:
# например, Telegram Bot API ожидает POST на sendMessage.
# Guard по-прежнему блокирует любой POST к остальным адресам.
TRUSTED_HOSTS = (
    "api.telegram.org",
    "telegram.org",
)

# ──────────────────────────────────────────────────────────────
#  «НАРУЖУ» И «ВНУТРЬ»: ЛОКАЛЬНЫЙ АДРЕС НЕ СЧЁТСЯ СЕТЕВЫМ КЛИЕНТОМ
# ──────────────────────────────────────────────────────────────
# Правило сформулировано так: наружу уходят только GET. Loopback — это не
# наружу: запрос на 127.0.0.1 не покидает машину и попадает в наш же процесс
# (стенд контент-менеджера именно так и работает — браузер → сервер → локальная
# база). Исключение намеренно самое узкое:
#
#   • только POST и только точное совпадение хоста с адресом самой машины;
#   • PUT/PATCH/DELETE и прочие изменяющие методы блокируются и здесь — на
#     локальном сервере их всё равно никто не ожидает;
#   • имя хоста берётся из URL, а не из «доверенного списка»: подделать его,
#     не оставаясь при этом на своей машине, нельзя;
#   • каждый такой запрос помечается в журнале как «ЛОКАЛЬНО», то есть
#     read-only наружу остаётся доказуемым постфактум.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback(url) -> bool:
    """URL указывает на эту же машину (адрес loopback)?"""
    return _host_from_url(url) in LOOPBACK_HOSTS


# ──────────────────────────────────────────────────────────────
#  ЕДИНСТВЕННОЕ ИСКЛЮЧЕНИЕ ВНУТРИ ИСКЛЮЧЕНИЯ: ВХОД В CRM
# ──────────────────────────────────────────────────────────────
# RedCat CRM выдаёт токен только запросом `POST /v1/auth/password` — другого
# легального способа получить доступ к данным «из скрипта» там нет
# (refresh-токена и ключей сервисного доступа у CRM не обнаружено). Отказываться от POST значило бы
# отказаться от CRM-сбора вообще, поэтому исключение сделано максимально узким
# и управляемым самим кодом, а не чужим словарём:
#
#   • разрешена точная пара «хост + путь», объявленная вызовом
#     `allow_login_endpoint()` (её делает `redcat.collection.crm_auth`);
#   • только POST: PUT/PATCH/DELETE на адрес логина всё равно блокируются;
#   • совпадение пути полное, с нормализацией слэша — «/v1/auth/password/evil»
#     и «/v1/auth/password?x=1» не пройдут;
#   • набор живёт только в памяти процесса: перезапуск возвращает guard
#     в состояние «ни одного POST наружу», если код логина не был импортирован.
#
# Данные пользователя при этом не затрагиваются: логин не изменяет ни записи
# CRM, ни права — это проверка подлинности, а не модификация.
_login_endpoints: set = set()


def allow_login_endpoint(url) -> str:
    """Разрешает POST ровно на этот адрес входа. Возвращает канонический ключ."""
    key = _login_key(url)
    if key:
        _login_endpoints.add(key)
    return key


def login_endpoints() -> tuple:
    """Что сейчас пропущено (для интерфейса и самопроверки)."""
    return tuple(sorted(_login_endpoints))


def _login_key(url) -> str:
    """`хост|путь` без query и фрагмента, с одним завершающим слэшем убраннным."""
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(str(url))
        host = (parts.hostname or "").lower()
        path = parts.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/") or "/"
        if not host or parts.query or parts.fragment:
            return ""
        return f"{host}|{path}"
    except Exception:  # noqa: BLE001
        return ""


def _is_login_endpoint(url) -> bool:
    return _login_key(url) in _login_endpoints



def _host_from_url(url) -> str:
    """Хост из URL без порта. Пустая строка, если не разобрать."""
    try:
        from urllib.parse import urlsplit
        return (urlsplit(str(url)).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _is_trusted(url) -> bool:
    """URL ведёт на один из доверенных хостов (или поддомен)?"""
    h = _host_from_url(url)
    if not h:
        return False
    return any(h == th or h.endswith("." + th) for th in TRUSTED_HOSTS)


class WriteRequestBlocked(RuntimeError):
    """Попытка отправить в API запрос, изменяющий данные."""


def set_audit_hook(fn) -> None:
    """Регистрирует функцию журналирования: fn(method, url, status, ms, note)."""
    global _audit_hook
    _audit_hook = fn


def blocked_count() -> int:
    """Сколько попыток записи было заблокировано за время работы процесса."""
    return _blocked_count


def _audit(method, url, status, ms, note=""):
    if _audit_hook is None:
        return
    try:
        _audit_hook(method, str(url), status, ms, note)
    except Exception as e:  # журнал никогда не должен ломать основную работу
        logging.debug("Журнал API недоступен: %s", e)


def check_method(method, url="") -> str:
    """Пропускает безопасный метод, иначе поднимает WriteRequestBlocked.

    Исключение: доверенные хосты (Telegram Bot API и т.п.) — им разрешён
    POST, потому что это единственный способ с ними работать, и они не
    имеют отношения к Redcat API. PUT/PATCH/DELETE и прочие изменяющие
    методы запрещены и доверенным хостам тоже: POST нужен Telegram,
    остальные методы — никем из доверенных сервисов не используются, а
    значимость исключения не должна зависеть от чужого словаря хостов.
    """
    global _blocked_count
    m = str(method or "").upper()
    if m in ALLOWED_METHODS:
        return m

    # POST к доверенному хосту — не блокируем. Другие методы — блокируем.
    if _is_trusted(url) and m == "POST":
        return m

    # POST в саму машину — это не запрос наружу (стенд: браузер → этот же
    # процесс). См. блок LOOPBACK_HOSTS выше: только POST, остальные
    # изменяющие методы блокируются и здесь.
    if m == "POST" and _is_loopback(url):
        _audit(m, url, None, 0, "ЛОКАЛЬНО")
        return m

    # POST на объявленный адрес входа в CRM — единственное исключение для
    # Redcat-инфраструктуры. См. блок `_login_endpoints` выше: совпадение
    # полное по «хост + путь», PUT/PATCH/DELETE здесь всё равно блокируются.
    if m == "POST" and _is_login_endpoint(url):
        _audit(m, url, None, 0, "РАЗРЕШЁН ВХОД")
        return m

    _blocked_count += 1
    kind = "изменяющий данные" if m in WRITE_METHODS else "неизвестный"
    message = (
        f"⛔ Запрос {m} к «{url}» заблокирован.\n"
        f"   Это {kind} метод, а приложение работает с API строго на чтение.\n"
        f"   Разрешены только: {', '.join(sorted(ALLOWED_METHODS))}.\n"
        f"   Если нужно что-то поправить в данных — правьте локальную копию\n"
        f"   во вкладке «Данные»: правки хранятся у вас и в API не уходят."
    )
    logging.error("Заблокирован %s %s", m, url)
    _audit(m, url, None, 0, "ЗАБЛОКИРОВАНО")
    raise WriteRequestBlocked(message)


# ──────────────────────────────────────────────────────────────
#  ПОДМЕНА ТОЧЕК ВХОДА
# ──────────────────────────────────────────────────────────────
def _install_requests() -> bool:
    try:
        import requests
    except ImportError:
        return False

    original = requests.sessions.Session.request
    if getattr(original, "_redcat_guarded", False):
        return True

    def guarded_request(self, method, url, *args, **kwargs):
        check_method(method, url)
        started = time.perf_counter()
        status = None
        try:
            response = original(self, method, url, *args, **kwargs)
            status = response.status_code
            return response
        finally:
            _audit(str(method).upper(), url, status,
                   round((time.perf_counter() - started) * 1000, 1))

    guarded_request._redcat_guarded = True
    requests.sessions.Session.request = guarded_request

    # Второй слой: Session.send(). Обычный путь request() сам вызывает
    # send(), но обходной вызов session.send(session.prepare_request(...))
    # минуя request() тоже должен блокироваться — иначе guard' можно
    # обойти на уровне транспорта. Проверка идемпотентна: GET/HEAD
    # проходят и здесь, и в request() без побочных эффектов.
    original_send = requests.sessions.Session.send
    if not getattr(original_send, "_redcat_guarded", False):
        def guarded_send(self, request, *args, **kwargs):
            check_method(getattr(request, "method", ""),
                         getattr(request, "url", ""))
            return original_send(self, request, *args, **kwargs)

        guarded_send._redcat_guarded = True
        requests.sessions.Session.send = guarded_send
    return True


def _install_aiohttp() -> bool:
    try:
        import aiohttp
    except ImportError:
        return False

    original = aiohttp.ClientSession._request
    if getattr(original, "_redcat_guarded", False):
        return True

    async def guarded_request(self, method, url, *args, **kwargs):
        check_method(method, url)
        started = time.perf_counter()
        status = None
        try:
            response = await original(self, method, url, *args, **kwargs)
            status = response.status
            return response
        finally:
            _audit(str(method).upper(), url, status,
                   round((time.perf_counter() - started) * 1000, 1))

    guarded_request._redcat_guarded = True
    aiohttp.ClientSession._request = guarded_request
    return True


def _conn_url(conn, path) -> str:
    """Адрес НАЗНАЧЕНИЯ запроса в виде URL, чтобы check_method увидел хост.

    У `http.client` хост живёт в объекте соединения (`conn.host`/`conn.port`), а
    в `request()` приходит только путь — поэтому URL собирается из обоих.

    Но `conn.host` — это не всегда пункт назначения: когда запрос идёт через
    прокси (а на Windows с локальным прокси вроде Clash/v2rayN так ходит
    почти весь urllib), соединение открыто к прокси, и `conn.host` = `127.0.0.1`.
    Настоящий адрес в этот момент лежит в `_tunnel_host` (для HTTPS поверх
    CONNECT) или в самом path как абсолютный URI (для обычного HTTP). Их и
    разбираем: иначе «локальный адрес прокси» выглядел бы как своя машина, и
    исключение для loopback выпустило бы наружу любой POST.
    """
    scheme = "https" if isinstance(conn, http.client.HTTPSConnection) else "http"
    tunnel = getattr(conn, "_tunnel_host", None)
    p = str(path or "")
    if tunnel:
        port = getattr(conn, "_tunnel_port", None)
        netloc = tunnel if not port or port in (80, 443) else f"{tunnel}:{port}"
        if not p.startswith("/"):
            p = "/" + p
        return f"{scheme}://{netloc}{p or '/'}"
    if p[:7].lower() == "http://" or p[:8].lower() == "https://":
        return p                        # прокси шлёт абсолютный URI — хост виден прямо в path
    host = getattr(conn, "host", "") or ""
    port = getattr(conn, "port", None)
    netloc = host if not port or port in (80, 443) else f"{host}:{port}"
    if p and not p.startswith("/") and "//" not in p:
        p = "/" + p
    return f"{scheme}://{netloc}{p or '/'}"


def _install_http_client() -> bool:
    """Третий слой: блокировка на самом низком штатном уровне — `http.client`.

    Через `HTTPConnection.request()` идут и `urllib.request.urlopen`, и `urllib3`
    (то есть и `requests` тоже). Пока guard стоял только на requests/aiohttp,
    прямой вызов urllib или http.client обходил его — инвариант «только чтение»
    держался не механикой, а тем, что такого кода в проекте нет. Теперь держится
    механикой: сокет не открывается, исключение поднимается до отправки.
    """
    original = http.client.HTTPConnection.request
    if getattr(original, "_redcat_guarded", False):
        return True

    def guarded_request(self, method, url, *args, **kwargs):
        check_method(method, _conn_url(self, url))
        return original(self, method, url, *args, **kwargs)

    guarded_request._redcat_guarded = True
    http.client.HTTPConnection.request = guarded_request
    return True


def install() -> dict:
    """Включает блокировку. Вызывать один раз при старте, до сетевых вызовов."""
    result = {"requests": _install_requests(), "aiohttp": _install_aiohttp(),
              "http.client": _install_http_client()}
    logging.info("Read-only guard включён: %s", result)
    return result


def status_text() -> str:
    """Короткая строка для вывода в консоль и в интерфейсе."""
    parts = []
    try:
        import requests
        guarded = (
            getattr(requests.sessions.Session.request, "_redcat_guarded", False)
            and getattr(requests.sessions.Session.send, "_redcat_guarded", False))
        parts.append("requests" if guarded else "requests(!)")
    except ImportError:
        pass
    try:
        import aiohttp
        parts.append("aiohttp" if getattr(
            aiohttp.ClientSession._request, "_redcat_guarded", False) else "aiohttp(!)")
    except ImportError:
        pass
    parts.append("http.client" if getattr(
        http.client.HTTPConnection.request, "_redcat_guarded", False)
        else "http.client(!)")
    return f"🔒 Только чтение (GET). Под защитой: {', '.join(parts) or 'нет клиентов'}"

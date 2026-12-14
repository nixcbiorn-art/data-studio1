"""web_http_util — проверка Host, лимит тела запроса, защита исходящих URL."""
from __future__ import annotations

import re


# ──────────────────────────────────────────────────────────────
#  МАРШРУТИЗАЦИЯ
# ──────────────────────────────────────────────────────────────
# Хосты, на которые можно отправлять Redcat-токен.
_REDCAT_HOSTS = ("redcat.ai",)


def _is_redcat_host(url: str) -> bool:
    """URL ведёт на *.redcat.ai (или сам redcat.ai)?"""
    try:
        import urllib.parse
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        return any(host == h or host.endswith("." + h)
                   for h in _REDCAT_HOSTS)
    except Exception:
        return False


# Лимит размера тела запроса: пачка CSV из 1000 строк
# укладывается с большим запасом, а 10-гигабайтный
# запрос не займёт сервер навсегда.
MAX_BODY_BYTES = 50 * 1024 * 1024   # 50 МБ


# ──────────────────────────────────────────────────────────────
#  ИМЯ ФАЙЛА ДЛЯ Content-Disposition
# ──────────────────────────────────────────────────────────────
_BAD_FN = re.compile(r"[^A-Za-z0-9._\-]")


def sanitize_filename(name, default: str = "export") -> str:
    """Оставляет в имени файла только безопасные символы.

    Имя приходит из query-параметров (?table=, ?source=, ?db=) или из БД,
    а потом попадает в заголовок Content-Disposition. Без фильтра туда
    можно было протащить перевод строки и второй заголовок ответа.
    """
    s = _BAD_FN.sub("", str(name or "").strip())
    s = s.strip(".")                      # «..» и хвостовые точки не нужны
    return s or default


# ──────────────────────────────────────────────────────────────
#  ОГРАНИЧЕНИЕ ВЫБОРКИ ИЗ QUERY
# ──────────────────────────────────────────────────────────────
LIMIT_MIN = 1
LIMIT_MAX = 1000


def clamp_limit(value, default: int = 500,
                minimum: int = LIMIT_MIN, maximum: int = LIMIT_MAX) -> int:
    """Превращает ?limit= из запроса в безопасное число строк выборки.

    LIMIT -1 в SQLite означает «без ограничения», поэтому значение
    обязательно зажимается в диапазон 1..1000. Нераспознанное — default.
    """
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        n = int(default)
    return max(minimum, min(n, maximum))


# ──────────────────────────────────────────────────────────────
#  СЕКРЕТЫ СРЕДИ ПАРАМЕТРОВ ИСТОЧНИКОВ
# ──────────────────────────────────────────────────────────────
# src.env_params() отдаёт ВСЕ REDCAT_* переменные: токен доступа, пароли
# IMAP/SMTP. Подставлять их в пользовательский URL нельзя — они уедут на
# произвольный хост. Параметр считается секретным, если его имя содержит
# одно из этих вхождений (сравнение регистронезависимое).
_SECRET_HINTS = ("token", "password", "passwd", "secret", "apikey",
                 "api_key", "credential", "key", "auth")


def is_secret_param(name: str) -> bool:
    n = (name or "").lower()
    return any(h in n for h in _SECRET_HINTS)


def non_secret_params(params: dict) -> dict:
    """Фильтрует словарь подстановок: секреты выкинуты, остальное как есть."""
    return {k: v for k, v in (params or {}).items()
            if not is_secret_param(str(k))}


# ──────────────────────────────────────────────────────────────
#  SSRF: куда пробному запросу ходить нельзя
# ──────────────────────────────────────────────────────────────
# Студия слушает 127.0.0.1, поэтому запрос «наружу» — это запрос с вашего
# компьютера. Локальные и служебные диапазоны закрыты по умолчанию; включить
# их можно явно: REDCAT_PROBE_ALLOW_PRIVATE=1 в .env.
_ALLOW_PRIVATE_ENV = "REDCAT_PROBE_ALLOW_PRIVATE"

# loopback, RFC1918, link-local (169.254 — метаданные облака), IPv6-local,
# multicast, reserved, unspecified.
_BLOCKED_NET_KINDS = ("is_private", "is_loopback", "is_link_local",
                      "is_reserved", "is_multicast", "is_unspecified")


def _private_probe_allowed() -> bool:
    import os
    if (os.environ.get(_ALLOW_PRIVATE_ENV) or "").strip() == "1":
        return True
    try:
        from redcat.web.web_env import read_env
        return read_env().get(_ALLOW_PRIVATE_ENV, "") == "1"
    except Exception:  # noqa: BLE001 — .env может быть недоступен
        return False


def _blocked_ip(ip: str):
    """Возвращает причину отказа для адреса; None — если адрес внешний."""
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return f"некорректный адрес {ip}"
    for kind in _BLOCKED_NET_KINDS:
        if getattr(addr, kind, False):
            return f"это локальный или служебный диапазон ({kind})"
    return None


def _assert_public_url(url: str) -> str:
    """Проверяет адрес пробного запроса и возвращает его же.

    Две дыры, которые здесь закрываются: подстановка секретов в URL
    (см. non_secret_params) и SSRF — запрос со студийного сервера в
    локальную сеть, на соседние порты или за токеном метаданных облака.
    Хост резолвится заранее, и если ХОТЬ ОДИН полученный адрес попадает
    в закрытый диапазон — отказываем.

    Бросает dataops.DataError — интерфейс отвечает 400 с понятным текстом.
    """
    import socket
    import urllib.parse
    from redcat.data import dataops

    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise dataops.DataError("Пробный запрос возможен только на "
                                "http:// или https://")
    host = (parsed.hostname or "").strip()
    if not host:
        raise dataops.DataError("В адресе не указан хост")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise dataops.DataError("В адресе указан некорректный порт")

    if _private_probe_allowed():
        return raw

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:  # noqa: BLE001
        raise dataops.DataError(f"Хост {host} не разрешается в адрес: {e}")
    if not infos:
        raise dataops.DataError(f"Хост {host} не разрешается ни в один адрес")

    for info in infos:
        sockaddr = info[4] or ()
        ip = str(sockaddr[0]) if sockaddr else ""
        reason = _blocked_ip(ip)
        if reason:
            raise dataops.DataError(
                f"Адрес {host} ({ip}) закрыт для пробного запроса: {reason}. "
                f"Если запрос в локальную сеть действительно нужен — "
                f"поставьте в .env {_ALLOW_PRIVATE_ENV}=1.")
    return raw


def public_get(url: str, headers: dict | None = None, timeout: int = 25):
    """GET с проверкой каждого редиректа.

    requests сам бы молча прошёл всю цепочку переходов, и внешний хост
    смог бы переадресовать запрос на 127.0.0.1 — поэтому редиректы
    идем вручную, и каждый новый адрес проходит _assert_public_url.
    Возвращает последний Response.
    """
    import requests
    import urllib.parse
    from redcat.data import dataops

    current = _assert_public_url(url)
    for _ in range(4):                     # больше четырёх переходов не бывает
        resp = requests.get(current, headers=headers or {},
                            timeout=timeout, allow_redirects=False)
        if resp.status_code not in (301, 302, 303, 307, 308):
            return resp
        location = resp.headers.get("Location") or ""
        if not location:
            return resp
        current = _assert_public_url(urllib.parse.urljoin(current, location))
    raise dataops.DataError("Слишком много редиректов при пробном запросе")


# ──────────────────────────────────────────────────────────────
#  ВЫБОРКА ДО ЛИМИТА БАЙТ (проба фида без скачивания всего файла)
# ──────────────────────────────────────────────────────────────
class SampledResponse:
    """Ответ, прочитанный только до лимита байт.

    Похож на requests.Response ровно в том, что нужно автогенератору
    (status_code / headers / content / json), и честно сообщает `sampled` —
    был ли документ обрезан. Последнее важно: по обрезанному образцу нельзя
    делать вывод о пагинации и о полном числе записей, и вызывающий код
    обязан это учитывать, а не гадать по длине тела.
    """

    def __init__(self, content: bytes, status_code: int, headers, sampled: bool):
        self.content = content or b""
        self.status_code = int(status_code)
        self.headers = headers or {}
        self.sampled = bool(sampled)

    @property
    def text(self) -> str:
        return self.content.decode(self._charset(), "replace")

    def _charset(self) -> str:
        ctype = str(self.headers.get("Content-Type") or "").lower()
        m = re.search(r"charset=([\w\-]+)", ctype)
        if m:
            return m.group(1)
        head = self.content[:2048].lower()
        m = re.search(rb"encoding=[\"']?([\w\-]+)", head)
        return (m.group(1).decode("ascii", "replace") if m else "utf-8")

    def json(self):
        import json as _json
        return _json.loads(self.text)


def public_get_limited(url: str, headers: dict | None = None, timeout: int = 25,
                       max_bytes: int = 2_000_000) -> SampledResponse:
    """GET, забирающий не больше `max_bytes` — для пробного образца большого фида.

    Тот же ручной обход редиректов через `_assert_public_url`, что у `public_get`:
    ограничение размера тела не должно превращаться в SSRF-лазейку. Дальше
    `stream=True`, `Range: bytes=0-N` и чтение по чанкам с закрытием соединения,
    чтобы сервер, игнорирующий Range, не вылил в память 34 МБ.

    `sampled=True` значит, что за лимитом точно остаётся текст: сервер ответил
    206 (он умеет Range и отдал кусок) либо мы упёрлись в потолок на 200.
    """
    import requests
    import urllib.parse
    from redcat.data import dataops

    max_bytes = max(1024, int(max_bytes))
    cap_headers = dict(headers or {})
    cap_headers.setdefault("Range", "bytes=0-%d" % (max_bytes - 1))

    current = _assert_public_url(url)
    for _ in range(4):
        resp = requests.get(current, headers=cap_headers, timeout=timeout,
                            allow_redirects=False, stream=True)
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location") or ""
            resp.close()
            if not location:
                break
            current = _assert_public_url(urllib.parse.urljoin(current, location))
            continue

        chunks, got, extra = [], 0, False
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                need = max_bytes - got
                if len(chunk) > need:
                    chunks.append(chunk[:need])
                    got += need
                    extra = True               # за лимитом ещё есть тело
                    break
                chunks.append(chunk)
                got += len(chunk)
                if got >= max_bytes:
                    extra = True
                    break
            # если чанков не было вовсе (сервер отдал пустое), got=0 и extra=False
        finally:
            resp.close()

        # 206Partial Content = сервер понял Range и отдал ровно пропуск,
        # значит документ продолжится за ним всегда, даже если чанки кончились.
        sampled = extra or resp.status_code == 206 or got >= max_bytes
        return SampledResponse(b"".join(chunks), resp.status_code,
                               dict(resp.headers), sampled)
    raise dataops.DataError("Слишком много редиректов при пробном запросе")

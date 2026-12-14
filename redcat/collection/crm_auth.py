"""
crm_auth — авторизация в RedCat CRM (crm.redcat.ai)
===================================================
Портал недвижимости (api.redcat.ai) ходит в API с токеном, который кто-то
вставил в `.env` руками, и живёт по заголовку `Authorization: Bearer …`.
У CRM другая схема, и она специально снята с живого трафика браузера:

  • токен выдаёт `POST /v1/auth/password` с телом `{"login", "password"}` —
    ручка неаутентифицированная, никаких cookies при этом не ставится;
  • ответ плоский JSON: `token`, `expiresAt`, `userId`, `tenantId`,
    `tenantName`, `fullName`, `roles`, `permissions`, `locale`;
  • сам токен — JWT на HS256, живёт ровно 12 часов (`exp - iat = 43200`),
    refresh-токена нет: пережить истечение можно только повторным логином;
  • в заголовках CRM-запросов токен идёт НЕ в `Authorization`, а в
    `X-Auth-Token`, и рядом обязателен `X-Tenant-Id` (должен совпадать с
    полем `tid` внутри токена).

Отдельно про `X-Tenant-Id`: внутри JWT зашит один тенант (`tid`), поэтому
подмена заголовка на чужой тенант доступа не даёт — для другого тенанта
нужен отдельный логин. Здесь это учитано: тенант берётся из ответа логина,
а не из воздуха.

Чего этот модуль НАМЕРЕННО не делает
------------------------------------
1. Не шлёт в CRM ничего, кроме GET, — кроме одного-единственного адреса
   логина. Право на POST объявляет сам модуль через
   `api_guard.allow_login_endpoint()` и только на точную пару
   (хост + путь). Даже если кто-то впишет в JSON-источник POST в
   `/api/tasks`, guard его заблокирует как и раньше.
2. Не печатает и не логирует токен и пароль. Наружу уходит только
   `redact(token)` — префикс и длина. Пароль читается из окружения и
   живёт в памяти процесса.
3. Не хранит токен в `.env`: кэш лежит в `.crm_token.json` (в `.gitignore`),
   потому что `.env` правят руками и часто копируют в переписку.

Как пользоваться
----------------
    from redcat.collection import crm_auth

    sess = crm_auth.session()                 # логин или токен из кэша
    rows = crm_auth.get_json("/api/tasks/counters")

Проверить своими руками: `python -m redcat.tools.crm_login` (или `crm_login.bat`).
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime

from redcat.core import api_guard, paths

# ──────────────────────────────────────────────────────────────
#  КОНСТАНТЫ И СХЕМА ДОГОВОРЁННОСТИ
# ──────────────────────────────────────────────────────────────
DEFAULT_BASE = "https://crm.redcat.ai"
LOGIN_PATH = "/v1/auth/password"

TOKEN_HEADER = "X-Auth-Token"
TENANT_HEADER = "X-Tenant-Id"

CACHE_FILE = paths.ROOT / ".crm_token.json"

# Токен перевыпускаем заранее: промежуток в 10 минут покрывает и долгий
# прогон сборщика, и нестыковку часов, и «токен умер на последней странице».
REFRESH_MARGIN_SEC = 600

# Запас на случай, если у ответа нет поля expiresAt, а JWT не разобрался.
FALLBACK_TTL_SEC = 11 * 3600


class CrmAuthError(RuntimeError):
    """Нет учётных данных, логин не прошёл или ответ не похож на ожидаемый."""


# ──────────────────────────────────────────────────────────────
#  ОКРУЖЕНИЕ
# ──────────────────────────────────────────────────────────────
def base_url() -> str:
    return (os.environ.get("REDCAT_CRM_BASE", "") or DEFAULT_BASE).rstrip("/")


def login_url() -> str:
    """Адрес логина. Заодно объявляет guard'у единственно разрешённый POST."""
    url = (os.environ.get("REDCAT_CRM_LOGIN_URL", "") or "").strip()
    url = url or f"{base_url()}{LOGIN_PATH}"
    api_guard.allow_login_endpoint(url)
    return url


def credentials() -> tuple[str, str]:
    login = (os.environ.get("REDCAT_CRM_LOGIN", "") or "").strip()
    password = os.environ.get("REDCAT_CRM_PASSWORD", "") or ""
    if not login or not password:
        raise CrmAuthError(
            "В .env не заданы REDCAT_CRM_LOGIN и/или REDCAT_CRM_PASSWORD.\n"
            "   Заполните их рядом со studio.py (образец — .env.example).\n"
            "   Токен портала (REDCAT_TOKEN) для CRM не подходит: у CRM\n"
            "   своя выдача по логину и паролю."
        )
    return login, password


# ──────────────────────────────────────────────────────────────
#  РАЗБОР ТОКЕНА: ДАТА ИСТОЧЕНИЯ — ПО САММУ JWT
# ─────────────────────────────────────────────────────────────
def _exp_from_jwt(token: str):
    """`exp` из JWT. Разбираем сами, без зависимостей и без доверия к строке."""
    try:
        import base64
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        exp = claims.get("exp")
        return int(exp) if exp else None
    except Exception:  # noqa: BLE001 — токен мог прийти непонятной формы
        return None


def _tenant_from_jwt(token: str):
    try:
        import base64
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("tid")
    except Exception:  # noqa: BLE001
        return None


def _exp_from_iso(value):
    """ISO-8601 с микросекундами и смещением (`2026-10-20T18:48:14.370711+00:00`)."""
    if not value:
        return None
    s = str(value).strip()
    try:
        from datetime import timezone
        s2 = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:  # noqa: BLE001
        return None


def expiry_of(payload: dict) -> int:
    """Момент истечения в unix-секундах: сначала JWT, потом expiresAt, потом запас."""
    exp = _exp_from_jwt(payload.get("token") or "")
    if exp:
        return exp
    exp = _exp_from_iso(payload.get("expiresAt"))
    if exp:
        return exp
    return int(time.time()) + FALLBACK_TTL_SEC


# ──────────────────────────────────────────────────────────────
#  КЭШ ТОКЕНА
# ──────────────────────────────────────────────────────────────
def load_cache() -> dict:
    try:
        if not CACHE_FILE.exists():
            return {}
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — битый кэш не должен ломать запуск
        return {}


def save_cache(payload: dict) -> None:
    try:
        CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        try:
            os.chmod(CACHE_FILE, 0o600)
        except Exception:  # noqa: BLE001 — на Windows chmod частичный, не беда
            pass
    except Exception as e:  # noqa: BLE001 — без кэша тоже работаем, просто логин каждый раз
        import logging
        logging.warning("Не удалось сохранить кэш токена CRM: %s", e)


def clear_cache() -> bool:
    try:
        if CACHE_FILE.exists():
            CACHE_FILE.unlink()
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def usable_from_cache() -> dict:
    """Кэш годен, если в нём есть токен и он живёт дольше запаса."""
    cached = load_cache()
    token = cached.get("token")
    if not token or cached.get("base") != base_url():
        return {}
    # Пароль могли сменить, а тенант — переставить: сверяемся с .env.
    login = (os.environ.get("REDCAT_CRM_LOGIN", "") or "").strip()
    if login and cached.get("login") and cached.get("login") != login:
        return {}
    if int(cached.get("expiresAt", 0)) - int(time.time()) <= REFRESH_MARGIN_SEC:
        return {}
    return cached


# ──────────────────────────────────────────────────────────────
#  ЛОГИН
# ──────────────────────────────────────────────────────────────
def _requests():
    try:
        import requests
    except ImportError as e:  # noqa: BLE001
        raise CrmAuthError(
            "Не установлен requests — без него сбор из CRM невозможен.\n"
            "   pip install -r requirements.txt"
        ) from e
    return requests


def login(force: bool = False, timeout: int | None = None) -> dict:
    """Возвращает годную сессию-данные: token + профиль.

    `force=True` — обойти кэш (например, после смены пароля).
    """
    if not force:
        cached = usable_from_cache()
        if cached:
            return cached

    requests = _requests()
    from redcat.collection.scrape_config import REQUEST_TIMEOUT
    url = login_url()
    login_name, password = credentials()

    try:
        resp = requests.post(
            url,
            json={"login": login_name, "password": password},
            headers={"Accept": "application/json",
                     "Content-Type": "application/json"},
            timeout=timeout or REQUEST_TIMEOUT,
        )
    except requests.exceptions.RequestException as e:  # noqa: BLE001
        raise CrmAuthError(f"CRM не отвечает на запрос входа: {e}") from e

    if resp.status_code == 401:
        raise CrmAuthError(
            "CRM отказал на входе (401) — логин или пароль не подходят.\n"
            "   Данные не подбираются и не повторяются: проверьте .env."
        )
    if resp.status_code >= 400:
        raise CrmAuthError(
            f"CRM ответил {resp.status_code} на {url}. "
            f"Первые 200 символов ответа: {redact_text(resp.text)[:200]}"
        )

    try:
        data = resp.json()
    except ValueError as e:  # noqa: BLE001
        raise CrmAuthError(
            f"Ответ входа не JSON: {redact_text(resp.text)[:200]}") from e

    token = data.get("token")
    if not token or str(token).count(".") != 2:
        raise CrmAuthError(
            "В ответе входа нет поля `token` с JWT — схема изменилась, "
            "проверьте, что адрес логина правильный.")

    tenant = ((os.environ.get("REDCAT_CRM_TENANT_ID", "") or "").strip()
              or data.get("tenantId") or _tenant_from_jwt(token) or "")

    payload = {
        "token": token,
        "tenantId": tenant,
        "expiresAt": expiry_of(data),
        "login": login_name,
        "base": base_url(),
        "userId": data.get("userId"),
        "fullName": data.get("fullName"),
        "tenantName": data.get("tenantName"),
        "roles": data.get("roles") or [],
        "permissions": data.get("permissions") or [],
        "locale": data.get("locale") or {},
        "issuedAt": int(time.time()),
    }
    save_cache(payload)
    return payload


# ──────────────────────────────────────────────────────────────
#  СЕССИЯ И ЗАПРОСЫ
# ──────────────────────────────────────────────────────────────
def headers_for(payload: dict) -> dict:
    """Заголовки CRM-запроса. Именно `X-Auth-Token`, а не Bearer."""
    h = {TOKEN_HEADER: payload["token"], "Accept": "application/json"}
    if payload.get("tenantId"):
        h[TENANT_HEADER] = payload["tenantId"]
    return h


def session(force: bool = False):
    """requests.Session, готовая слать GET в CRM от имени пользователя."""
    return session_from(login(force=force))


def session_from(payload: dict):
    """Сессия из уже полученных данных входа — чтобы не логиниться дважды.

    Нужна сборщику: он один вызывает `login()` ради токена для асинхронного
    дробления, а сессию строит из того же payload.
    """
    requests = _requests()
    sess = requests.Session()
    sess.trust_env = False  # игнорировать HTTP_PROXY/HTTPS_PROXY — как в остальном сборщике
    sess.headers.update(headers_for(payload))
    return sess


def absolute_url(path_or_url: str) -> str:
    s = str(path_or_url or "").strip()
    if s.startswith("http://") or s.startswith("https://"):
        return s
    if not s.startswith("/"):
        s = "/" + s
    return base_url() + s


def get_json(path_or_url: str, sess=None, timeout: int | None = None,
             retry: bool = True, params: dict | None = None):
    """GET одного эндпоинта CRM с одним автоперелогном на 401.

    401 здесь означает «токен протух в середине прогона», а не «нет прав»:
    кэш сбрасывается, логин повторяется, запрос идёт заново — один раз.
    """
    requests = _requests()
    from redcat.collection.scrape_config import REQUEST_TIMEOUT
    own = sess is None
    sess = sess or session()
    url = absolute_url(path_or_url)
    try:
        resp = sess.get(url, params=params, timeout=timeout or REQUEST_TIMEOUT)
    except requests.exceptions.RequestException as e:  # noqa: BLE001
        raise CrmAuthError(f"Сеть: CRM не ответил на GET {url}: {e}") from e

    if resp.status_code == 401 and retry:
        clear_cache()
        return get_json(path_or_url, sess=session(force=True), timeout=timeout,
                        retry=False, params=params)
    if resp.status_code >= 400:
        raise CrmAuthError(
            f"CRM ответил {resp.status_code} на GET {url}: "
            f"{redact_text(resp.text)[:200]}")

    try:
        return resp.json()
    except ValueError as e:  # noqa: BLE001
        raise CrmAuthError(f"GET {url} вернул не JSON: {redact_text(resp.text)[:120]}") from e
    finally:
        if own:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass


# ──────────────────────────────────────────────────────────────
#  БЕЗОПАСНЫЙ ДЛЯ ЛОГОВ ВИД
# ──────────────────────────────────────────────────────────────
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}")


def redact(token) -> str:
    """Токен наружу не печатаем: только префикс и длина."""
    t = str(token or "")
    if not t:
        return "(пусто)"
    return f"{t[:10]}… ({len(t)} симв.)"


def redact_text(text) -> str:
    """Заменяет любые JWT-подобные подстроки в чужом тексте (логи, сообщения об ошибках)."""
    return _JWT_RE.sub("[токен скрыт]", str(text or ""))


def status(payload: dict | None = None) -> dict:
    """Что можно показать человеку и интерфейсу без секретов."""
    p = payload or load_cache()
    exp = int(p.get("expiresAt") or 0)
    left = exp - int(time.time()) if exp > 0 else None
    roles = [r.get("code") if isinstance(r, dict) else str(r) for r in (p.get("roles") or [])]
    return {
        "base": p.get("base") or base_url(),
        "login": p.get("login") or (os.environ.get("REDCAT_CRM_LOGIN", "") or ""),
        "tenantId": p.get("tenantId"),
        "tenantName": p.get("tenantName"),
        "fullName": p.get("fullName"),
        "roles": roles,
        "permissions": len(p.get("permissions") or []),
        "token": redact(p.get("token")),
        "hasToken": bool(p.get("token")),
        "expiresAt": datetime.fromtimestamp(exp).strftime("%d.%m.%Y %H:%M") if exp > 0 else None,
        # None, а не «-1792481033»: токена ещё нет — остаток не отрицательный,
        # его нет. Интерфейс рисует по этому полю и «истёк», и «—».
        "secondsLeft": left,
        "usable": bool(p.get("token")) and (left or 0) > REFRESH_MARGIN_SEC,
        "cacheFile": CACHE_FILE.name,
    }

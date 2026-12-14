"""web_routes_crm — экран «RedCat CRM» (/crm.html): вход, ключи и CRM-источники.

Страница отвечает на три вопроса:
  1. есть ли у приложения логин/пароль CRM и действующий токен;
  2. какие источники собираются по CRM-схеме (``auth_realm: "crm"``);
  3. чем проверить, что CRM действительно отдаёт нужные ручки.

Что отсюда наружу НЕ уходит
---------------------------
Пароль из формы назначается в .env и в окружение процесса — обратно в браузер
он не возвращается ни в каком виде (в ответах только признак ``hasPassword``).
Токен тоже: ``crm_auth.status()`` отдаёт замаскированный вид (префикс +
длина), а тексты ошибок проходят через ``redact_text()`` — JWT туда попасть
не может.

Окружение процесса
------------------
``redcat.collection.crm_auth`` читает ``REDCAT_CRM_*`` из ``os.environ``, а
веб-сервер .env не поднимает (его поднимает сборщик). Поэтому каждый вход
сюда идёт через ``push_to_process(env_values())``: значение из файла
становится значением в процессе, и кнопка «Войти» работает без перезапуска
студии. Файл — источник истины: ключа нет в .env и нет в процессе → он пуст.

POST сюда — это локальный 127.0.0.1 (пишет .env на вашем диске). Наружу от
сюда уходит один-единственный POST на адрес входа CRM; всё остальное — GET,
как и гарантирует api_guard.
"""
from __future__ import annotations

import os
import re
import sqlite3
from urllib.parse import urlparse

from redcat.core import api_guard
from redcat.web.web_config import ENV_FILE, DATA_DB
from redcat.web.web_env import read_env, upsert_env

# Ключи .env, к которым у экрана есть доступ. Больше страница не трогает.
KEY_LOGIN = "REDCAT_CRM_LOGIN"
KEY_PASSWORD = "REDCAT_CRM_PASSWORD"
KEY_BASE = "REDCAT_CRM_BASE"
KEY_TENANT = "REDCAT_CRM_TENANT_ID"
# Токен кабинета (шлюз gw.app.redcat-infra.ru) — сюда же, чтобы ключи одного
# переехавшего RedCat жили на одном экране. Значение не отдаётся в браузер
# ни в каком виде, только признак «задан».
KEY_CABINET_TOKEN = "REDCAT_CABINET_TOKEN"
KEY_CABINET_TENANT = "REDCAT_CABINET_TENANT_ID"
ENV_KEYS = (KEY_LOGIN, KEY_PASSWORD, KEY_BASE, KEY_TENANT,
            KEY_CABINET_TOKEN, KEY_CABINET_TENANT)

# Имя таблицы = ключ источника. В sqlite имя в кавычках не параметризуется,
# поэтому пускаем только то, что реально может быть ключом из config/sources.
_TABLE_RE = re.compile(r"^[a-z0-9_]{1,64}$")

# Ключ ручки для --only: такое же ограничение, что и у имён инструментов.
_PROBE_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")

_MAX_CLIENT_ERROR = 500


class CrmEnvError(ValueError):
    """Значение из формы нельзя записать в .env (адрес не CRM-подобный)."""


# ──────────────────────────────────────────────────────────────
#  КЛЮЧИ .env ↔ ОКРУЖЕНИЕ ПРОЦЕССА
# ──────────────────────────────────────────────────────────────
def env_values() -> dict:
    """CRM-ключи: сначала .env, потом окружение процесса (файл важнее)."""
    on_disk = read_env()
    out = {}
    for key in ENV_KEYS:
        value = (on_disk.get(key) or "").strip() or (os.environ.get(key) or "").strip()
        out[key] = value
    return out


def push_to_process(values: dict) -> None:
    """Делает прочитанное из .env окружением процесса — без перезапуска студии."""
    for key in ENV_KEYS:
        value = (values or {}).get(key) or ""
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def _auth():
    """crm_auth импортируется поздним вызовом: просмотр данных не требует requests."""
    from redcat.collection import crm_auth
    return crm_auth


def _cabinet():
    """Контур доступа шлюза кабинета — тем же поздним импортом."""
    from redcat.collection import cabinet_auth
    return cabinet_auth


def normalize_base(raw) -> str:
    """Проверяет и «причёсывает» адрес CRM. Пустая строка = адрес по умолчанию.

    Здесь нельзя принять что угодно: адрес входа строится как base +
    /v1/auth/password, а guard разрешает POST ровно этому адресу. Path и query
    мы отрезаем, остаётся только схема и хост (порт можно). Логин-пароль в
    URL («https://a:b@host/») отклоняем — это не адрес, а способ что-то спрятать.
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if "://" not in s:
        raise CrmEnvError("Адрес CRM должен начинаться с https://")
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https"):
        raise CrmEnvError(f"Непонятная схема адреса CRM: {parsed.scheme!r}")
    if not parsed.netloc:
        raise CrmEnvError("В адресе CRM не узнался хост")
    if parsed.username or parsed.password:
        raise CrmEnvError("Логин и пароль CRM пишутся в отдельные поля, "
                          "а не в адрес")
    if parsed.path.strip("/") or parsed.query or parsed.fragment:
        raise CrmEnvError("Укажите только адрес сервера, без пути и параметров "
                          "(ручка входа /v1/auth/password добавится сама)")
    return f"{parsed.scheme}://{parsed.netloc}"


# ──────────────────────────────────────────────────────────────
#  ОТВЕТЫ ДЛЯ СТРАНИЦЫ
# ──────────────────────────────────────────────────────────────
def row_count(table) -> int | None:
    """Сколько строк собрано в таблице источника. None — таблицы ещё нет."""
    if not _TABLE_RE.match(str(table or "")) or not DATA_DB.exists():
        return None
    try:
        con = sqlite3.connect(str(DATA_DB), timeout=5)
        try:
            return int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        finally:
            con.close()
    except sqlite3.Error:
        return None


def sources() -> list:
    """Источники вне портала: CRM (`crm`) и шлюз кабинета (`cabinet`)."""
    from redcat.web.web_data import load_specs
    out = []
    for key, spec in sorted(load_specs().items()):
        if getattr(spec, "external", False):
            continue
        realm = getattr(spec, "auth_realm", "")
        if realm not in ("crm", "cabinet"):
            continue
        deps = list(getattr(spec, "depends_on", []) or [])
        # Дробление ленты идёт по значениям родителя — для квартир, корпусов и
        # типов объектов это справочник ЖК, и в спеке оно `split_values_from`,
        # а не `depends_on`. Снять на экране «ЖК», оставив «Квартиры», можно —
        # и получить пустую ленту: сборщик источник пропустит (scrape_collect),
        # а пользователю это выглядит как сломанный сбор. Родитель показываем
        # той же строкой «зависит от».
        parent = getattr(spec, "split_values_from", "") or ""
        if parent and parent != spec.key and parent not in deps:
            deps.append(parent)
        out.append({"key": spec.key,
                    "title": spec.title or spec.key,
                    "url": spec.url,
                    "realm": realm,
                    "enabled": bool(getattr(spec, "enabled", True)),
                    "dependsOn": deps,
                    "rows": row_count(spec.key)})
    return out


def source_counts() -> dict:
    """Сколько источников у каждого realm — нужно, чтобы сказать «crm-спеков нет»."""
    from redcat.web.web_data import load_specs
    crm = cabinet = portal = 0
    for spec in load_specs().values():
        if getattr(spec, "external", False):
            continue
        realm = getattr(spec, "auth_realm", "")
        if realm == "crm":
            crm += 1
        elif realm == "cabinet":
            cabinet += 1
        else:
            portal += 1
    return {"crm": crm, "cabinet": cabinet, "portal": portal}


def probes() -> list:
    """Список ручек, которые разбирает --probe (берём из CLI, не дублируя)."""
    from redcat.tools import crm_login
    return [{"key": k, "url": u, "note": d} for (k, u, d) in crm_login.PROBES]


def _error_text(crm_auth, exc) -> str:
    return crm_auth.redact_text(f"{type(exc).__name__}: {exc}")[:_MAX_CLIENT_ERROR]


def status() -> dict:
    """Всё, что видно на странице: ключи, текущая сессия, guard, источники."""
    crm_auth = _auth()
    values = env_values()
    push_to_process(values)
    # Заодно объявляет guard'у адрес входа — список разрешений на экране
    # отражает реальное состояние процесса, а не то, что «должно быть».
    login_url = crm_auth.login_url()
    return {
        "ok": True,
        "auth": crm_auth.status(),
        "env": {
            "login": values[KEY_LOGIN],
            "hasPassword": bool(values[KEY_PASSWORD]),
            "base": values[KEY_BASE],
            "defaultBase": crm_auth.DEFAULT_BASE,
            "effectiveBase": crm_auth.base_url(),
            "tenant": values[KEY_TENANT],
            "envFile": ENV_FILE.name,
        },
        "loginUrl": login_url,
        "cabinet": _cabinet().status(),
        "guard": {
            "allowedPost": list(api_guard.login_endpoints()),
            "blocked": api_guard.blocked_count(),
            "allowedMethods": sorted(api_guard.ALLOWED_METHODS),
        },
        "sources": sources(),
        "counts": source_counts(),
        "cacheFile": crm_auth.CACHE_FILE.name,
    }


def save(body: dict) -> dict:
    """Пишет CRM-ключи в .env. Пароль обратно не отдаёт — никогда."""
    crm_auth = _auth()
    updates: dict = {}

    login = str(body.get("login") or "").strip()
    if login:
        updates[KEY_LOGIN] = login

    # Пустое поле пароля = «не трогать сохранённый»: показать старый пароль
    # страница не может, а затирать его молча было бы неправильно.
    password = body.get("password")
    if password is not None and str(password).strip():
        updates[KEY_PASSWORD] = str(password)

    try:
        base = normalize_base(body.get("base"))
    except CrmEnvError as e:
        return {"ok": False, "error": str(e)}
    # Поле «адрес» на странице заполнено всегда (там дефолт) — пустая строка
    # означает «сбросить на адрес по умолчанию», и это тоже запись.
    if str(body.get("base") or "") != "":
        updates[KEY_BASE] = base
    # Ключ тенанта пишем только если поле реально приходило: `{}` без тела —
    # это не «очистить тенант», а «ничего не прислали».
    if body.get("tenant") is not None:
        updates[KEY_TENANT] = str(body.get("tenant") or "").strip()

    # Токен кабинета — тот же «пусто = не трогать», что и у пароля: старый
    # значение страница не покажет, а затирать его молча нельзя.
    cabinet_token = body.get("cabinetToken")
    if cabinet_token is not None and str(cabinet_token).strip():
        updates[KEY_CABINET_TOKEN] = str(cabinet_token).strip()
    if body.get("cabinetTenant") is not None:
        updates[KEY_CABINET_TENANT] = str(body.get("cabinetTenant") or "").strip()

    if not updates:
        # Пустой вызов (маршрут дёрнули без полей) не должен ни стирать
        # сохранённые ключи, ни создавать в .env пустые строки.
        values = env_values()
        return {"ok": True, "saved": [],
                "hasPassword": bool(values.get(KEY_PASSWORD)),
                "note": "Полей с правками не пришло — в .env ничего не меняем.",
                "auth": crm_auth.status()}

    # Отдельного «без ключа сохранять нельзя» больше нет: каталог ЖК шлюз
    # отдаёт анонимно по X-Tenant-Id, так что пустые CRM-поля — это не ошибка
    # записи, а честно подписанное состояние (его покажет status()).
    note = "Ключи записаны в .env. Смену адреса CRM guard узнаёт только при " \
           "следующем запуске приложения."
    if not env_values()[KEY_LOGIN] and not env_values()[KEY_CABINET_TOKEN]:
        note += (" Ни логина CRM, ни токена кабинета нет: ЖК, корпуса и "
                 "квартиры соберутся анонимно, а CRM-источники и тарифные "
                 "карты — нет.")

    try:
        written = upsert_env(updates)
    except ValueError as e:  # EnvValueError — значение из двух строк
        return {"ok": False, "error": str(e)}

    # Только что записанное важнее того, что прочитаем с диска: иначе экран
    # зависит от времени стирания/перечитывания файла. Пустое значение
    # означает «ключа в .env больше нет» — push_to_process его из процесса уберёт.
    values = env_values()
    values.update(written or updates)
    push_to_process(values)
    return {"ok": True,
            "saved": sorted(k for k in (written or updates)),
            # Пароль не возвращаем и не подсказываем длиной: только признак.
            "hasPassword": bool(values.get(KEY_PASSWORD)),
            "note": note,
            "auth": crm_auth.status()}


def login_now(body: dict) -> dict:
    """Входит в CRM от имени приложения. force — забыть кэш и зайти заново."""
    crm_auth = _auth()
    push_to_process(env_values())
    force = bool((body or {}).get("force"))
    try:
        payload = crm_auth.login(force=force)
    except crm_auth.CrmAuthError as e:
        return {"ok": False, "error": crm_auth.redact_text(str(e))[:_MAX_CLIENT_ERROR],
                "auth": crm_auth.status()}
    except Exception as e:  # noqa: BLE001 — экран не должен падать из-за сети
        return {"ok": False, "error": _error_text(crm_auth, e),
                "auth": crm_auth.status()}
    return {"ok": True, "auth": crm_auth.status(payload),
            "note": f"Вход выполнен: {payload.get('fullName') or payload.get('login')}"}


def clear_cache(body: dict | None = None) -> dict:
    crm_auth = _auth()
    removed = crm_auth.clear_cache()
    return {"ok": True, "removed": removed, "auth": crm_auth.status(),
            "note": "Кэш токена удалён" if removed else "Кэша токена и не было"}


def probe_tool(body: dict) -> dict:
    """Запускает `crm_login --probe` фоном (тот же ToolsRunner, что и «Инструменты»).

    Ручки берём из CLI-списка: кнопка не может попросить probe по пути,
    которого нет в реестре, а значит и в лог не уедет произвольная строка.
    """
    from redcat.web.web_runners import TOOLS, TOOLS_RUNNER
    tool = next((t for t in TOOLS if t["key"] == "crm_probe"), None)
    if tool is None:
        return {"ok": False, "error": "В реестре инструментов нет crm_probe."}
    requested = [str(k) for k in ((body or {}).get("only") or []) if str(k).strip()]
    valid = {p["key"] for p in probes()}
    bad = [k for k in requested
           if not _PROBE_KEY_RE.match(k) or k not in valid]
    if bad:
        return {"ok": False,
                "error": "Неизвестные ручки: " + ", ".join(bad),
                "known": sorted(valid)}
    args = list(tool.get("args") or [])
    if requested:
        args += ["--only"] + requested
    return TOOLS_RUNNER.start(dict(tool, args=args))


# ──────────────────────────────────────────────────────────────
#  МАРШРУТЫ
# ──────────────────────────────────────────────────────────────
class CrmRoutes:
    """Маршруты экрана CRM. Возвращают True, если маршрут их."""

    def _api_crm_get(self, route, one=None) -> bool:
        if route == "crm_status":
            self._send(status())
            return True
        if route == "crm_probes":
            self._send({"items": probes()})
            return True
        return False

    def _api_crm_post(self, route, body) -> bool:
        if route == "crm_save":
            self._send(save(body))
            return True
        if route == "crm_login":
            self._send(login_now(body))
            return True
        if route == "crm_clear":
            self._send(clear_cache(body))
            return True
        if route == "crm_probe":
            self._send(probe_tool(body))
            return True
        return False

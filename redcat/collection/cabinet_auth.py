"""cabinet_auth — доступ к новому шлюзу RedCat (gw.app.redcat-infra.ru).

Переезд платформы
-----------------
`api.redcat.ai` больше не отдаёт данные: на `GET /api/v1/auth/me` он отвечает
410 «Кабинет переехал на agent.redcat.ai — обновите страницу». Каталог ЖК,
корпуса и тарифные карты теперь живёт на шлюзе кабинета —
``https://gw.app.redcat-infra.ru/api/v1/...``. Это же имя зашито в бандл
нового кабинета как `EXPO_PUBLIC_GATEWAY`.

Контур доступа (снят с живой сессии кабинета, см. запись трафика)
------------------------------------------------------------------
  • `X-Tenant-Id: ru-redcat` — обязателен всегда, без него шлюз не отвечает;
  • `Authorization: Bearer <сеансовый токен>` — опционален. Токен НЕ JWT:
    opaque строка ~57 символов из `A-Za-z0-9_-`, выдаётся входом кабинета
    (`request-code` / `verify` / `handoff/exchange`). Наружу уходят только
    GET: `guard` блокирует любые POST/PUT/PATCH/DELETE, поэтому токен отсюда
    не запрашивается — его берёте вы из своей же сессии.

Почему анонимно — это норма, а не костыль
------------------------------------------
Каталожные ручки шлюза (`/estate/housing_complexes`, `/{uuid}`,
`show-apartments-data`, `show_object_types`, `/estate/apartments/fast`)
проверялись живьём: они отдают 200 с одним только `X-Tenant-Id`. Значит для
сбора ЖК сборщику не нужен ничей секрет, и передавать туда CRM-токен или
токен портала незачем — это чужие контуры доступа, а у каждого секрета есть
собственный адрес, куда его положено слать.

Отдельный класс — то, что анонимно закрыто
-------------------------------------------
`/estate/regulation_tariff_cards`, регламенты и админские ручки без сеансового
токена кабинета отвечают 401. Поэтому `status()["hasToken"]` честно говорит,
откроется ли эта половина, а соответствующие спеки остаются `enabled: false`,
пока `REDCAT_CABINET_TOKEN` не задан.
"""
from __future__ import annotations

import os

DEFAULT_BASE = "https://gw.app.redcat-infra.ru"
DEFAULT_TENANT = "ru-redcat"

KEY_TOKEN = "REDCAT_CABINET_TOKEN"
KEY_TENANT = "REDCAT_CABINET_TENANT_ID"
KEY_BASE = "REDCAT_CABINET_BASE"
ENV_KEYS = (KEY_TOKEN, KEY_TENANT, KEY_BASE)

#: Ручки, которые шлюз отдаёт только по сеансовому токену кабинета.
NEEDS_TOKEN_HINT = ("тарифные карты и регламенты шлюз без токена кабинета "
                    "не отдаёт (401)")


def value(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def token() -> str:
    return value(KEY_TOKEN)


def tenant() -> str:
    return value(KEY_TENANT, DEFAULT_TENANT) or DEFAULT_TENANT


def base() -> str:
    return (value(KEY_BASE, DEFAULT_BASE) or DEFAULT_BASE).rstrip("/")


def source() -> str:
    """Чем сегодня авторизуемся: `cabinet` (есть токен) | `anonymous`."""
    return "cabinet" if token() else "anonymous"


def redact(value: str) -> str:
    """Маска секрета: только префикс и длина — значение не уходит в логи."""
    v = str(value or "")
    if not v:
        return "(пусто)"
    return f"{v[:6]}…[длина {len(v)}]"


def headers(override_token: str | None = None) -> dict:
    """Заголовки шлюза: тенант всегда, Bearer — только если свой токен задан.

    Сюда не попадают ни токен портала, ни CRM-токен: у шлюза своя схема, а
    каталожные ручки открыты анонимно (см. модульный докстринг).
    """
    out = {"Accept": "application/json", "X-Tenant-Id": tenant()}
    tok = (override_token if override_token is not None else token())
    if tok:
        out["Authorization"] = f"Bearer {tok}"
    return out


def session():
    """requests.Session с заголовками шлюза — создаётся всегда."""
    import requests
    s = requests.Session()
    s.trust_env = False
    s.headers.update(headers())
    return s


def status() -> dict:
    src = source()
    notes = []
    if src == "cabinet":
        notes.append("авторизуемся сеансовым токеном кабинета: открыты и ЖК, "
                     "и тарифные карты/регламенты")
    else:
        notes.append("токена кабинета нет — каталог ЖК, корпуса и лента квартир "
                     "собираются анонимно по X-Tenant-Id; " + NEEDS_TOKEN_HINT)
    return {
        "ok": True,
        "source": src,
        "base": base(),
        "defaultBase": DEFAULT_BASE,
        "tenant": tenant(),
        "token": redact(token()) if token() else None,
        "hasToken": bool(token()),
        "envKeys": list(ENV_KEYS),
        "notes": notes,
    }

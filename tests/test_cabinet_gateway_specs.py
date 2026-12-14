"""Контур шлюза кабинета (gw.app.redcat-infra.ru) и спеки ЖК по нему.

После переезда платформы (`api.redcat.ai` отдаёт 410) каталог ЖК собирается с
нового шлюза, и доступ там устроен не так, как на портале: `X-Tenant-Id`
обязателен всегда, а `Authorization: Bearer` нужен только закрытой половине
ручек (тарифные карты, регламенты). Отсюда четыре вещи, которые без теста
поломаются молча:

1. заголовки шлюза не утаскивают чужие секреты — ни `REDCAT_TOKEN` портала,
   ни CRM-токен на этот хост не уходят (и наоборот: токен портала не уезжает
   на чужие домены в обходе дробления);
2. без всяких учётных данных сессия всё равно есть: сбор ЖК обязан идти
   анонимно, а не «пропущен, нет доступа»;
3. спеки шлюза зарегистрированы с realm "cabinet", а старые портал-спеки
   выключены, но не удалены — их ключи читают downstream-модули;
4. экран CRM это отражает: статус шлюза приходит, а сохранение одних лишь
   шлюзовых ключей больше не блокируется отсутствием логина CRM.

Сети нет: все проверки — над заголовками, реестром спеков и словарями
веб-слоя.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcat.collection import cabinet_auth, crm_auth
from redcat.collection.scrape_split import _auth_headers
from redcat.sources import registry as src
from redcat.web import web_routes_crm

GATEWAY = "gw.app.redcat-infra.ru"
ROOT = Path(__file__).resolve().parent.parent
FAKE_JWT = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
            ".eyJzdWIiOiIxIn0.ZGV2LW5vdC1hLXJlYWwtdG9rZW4")
FAKE_CABINET_TOKEN = "ses_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP"
FAKE_PORTAL_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwb3J0YWwifQ.por-tal-sig"


@pytest.fixture(scope="module", autouse=True)
def loaded_registry():
    """Реестр пуст, пока конфиги не прочитаны: сборщик грузит их сам, тест
    обязан сделать то же самое, иначе `src.get()` вернёт None."""
    for d in ("config/sources", "config/sources_external"):
        src.load_from_dir(ROOT / d)
    return src.all_sources()


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """Ноль ключей доступа: ни кабинета, ни CRM, ни портала."""
    for key in (*cabinet_auth.ENV_KEYS, "REDCAT_TOKEN",
                "REDCAT_CRM_LOGIN", "REDCAT_CRM_PASSWORD",
                "REDCAT_CRM_BASE", "REDCAT_CRM_TENANT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(crm_auth, "CACHE_FILE", tmp_path / ".crm_token.json")
    monkeypatch.setattr(web_routes_crm, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(web_routes_crm, "read_env", lambda: {})
    saved: dict = {}
    monkeypatch.setattr(web_routes_crm, "upsert_env",
                        lambda updates: saved.update(updates) or dict(updates))
    return SimpleNamespace(monkeypatch=monkeypatch, saved=saved, tmp=tmp_path)


def _set_creds(monkeypatch):
    """Все три контура доступа сразу: проверяем, что на шлюз уходит только своё."""
    monkeypatch.setenv(cabinet_auth.KEY_TOKEN, FAKE_CABINET_TOKEN)
    monkeypatch.setenv("REDCAT_TOKEN", FAKE_PORTAL_TOKEN)
    crm_auth.save_cache({"token": FAKE_JWT, "tenantId": "ru-redcat",
                         "expiresAt": 9_999_999_999, "login": "a@example.com",
                         "base": crm_auth.base_url()})


# ──────────────────────────────────────────────────────────────
#  ЗАГОЛОВКИ ШЛЮЗА
# ──────────────────────────────────────────────────────────────
def test_tenant_header_is_always_there_and_token_only_when_configured(clean_env):
    h = cabinet_auth.headers()
    assert h["X-Tenant-Id"] == cabinet_auth.DEFAULT_TENANT
    assert "Authorization" not in h, "без токена кабинета Bearer появился сам"
    assert cabinet_auth.source() == "anonymous"

    clean_env.monkeypatch.setenv(cabinet_auth.KEY_TOKEN, FAKE_CABINET_TOKEN)
    h2 = cabinet_auth.headers()
    assert h2["Authorization"] == f"Bearer {FAKE_CABINET_TOKEN}"
    assert h2["X-Tenant-Id"] == cabinet_auth.DEFAULT_TENANT
    assert cabinet_auth.source() == "cabinet"


def test_foreign_secrets_never_reach_the_gateway(clean_env):
    """Токен портала и CRM-токен — чужие ключи: на шлюзе их быть не должно."""
    _set_creds(clean_env.monkeypatch)
    blob = json.dumps(cabinet_auth.headers(), ensure_ascii=False)
    assert FAKE_JWT not in blob and FAKE_PORTAL_TOKEN not in blob
    session = cabinet_auth.session()
    assert FAKE_JWT not in json.dumps(dict(session.headers))
    assert FAKE_PORTAL_TOKEN not in json.dumps(dict(session.headers))
    assert dict(session.headers)["Authorization"] == f"Bearer {FAKE_CABINET_TOKEN}"


def test_anonymous_session_exists_so_collection_is_not_skipped(clean_env):
    """Раньше без учётных данных shлюзовые источники пропускались; ЖК открыты
    анонимно — сессия обязана быть и без единого ключа."""
    assert cabinet_auth.source() == "anonymous"
    session = cabinet_auth.session()
    assert session is not None
    assert session.headers.get("X-Tenant-Id") == cabinet_auth.DEFAULT_TENANT
    assert "Authorization" not in session.headers
    st = cabinet_auth.status()
    assert st["ok"] is True and st["hasToken"] is False
    assert "X-Tenant-Id" in " ".join(st["notes"])


def test_status_masks_the_token_it_holds(clean_env):
    _set_creds(clean_env.monkeypatch)
    st = cabinet_auth.status()
    assert FAKE_CABINET_TOKEN not in json.dumps(st, ensure_ascii=False)
    assert st["token"] == cabinet_auth.redact(FAKE_CABINET_TOKEN)
    assert st["hasToken"] is True and st["source"] == "cabinet"


def test_base_and_tenant_are_overridable(clean_env):
    clean_env.monkeypatch.setenv(cabinet_auth.KEY_BASE, "https://gw.example.test/")
    clean_env.monkeypatch.setenv(cabinet_auth.KEY_TENANT, "ru-other")
    assert cabinet_auth.base() == "https://gw.example.test"
    assert cabinet_auth.headers()["X-Tenant-Id"] == "ru-other"


# ──────────────────────────────────────────────────────────────
#  СПЕКИ ЖК НА ШЛЮЗЕ
# ──────────────────────────────────────────────────────────────
GW_KEYS = ("housing_complexes", "apartments_estates",
           "housing_complex_object_types", "apartments")


def _spec(key):
    spec = src.get(key)
    assert spec is not None, f"источник {key} не зарегистрирован"
    return spec


def test_gateway_specs_live_in_the_cabinet_realm():
    for key in GW_KEYS:
        spec = _spec(key)
        assert spec.auth_realm == "cabinet", f"{key}: не в контуре шлюза"
        assert not spec.external
        assert GATEWAY in spec.resolved_url({}) or GATEWAY in (spec.split_url_template or "")


def test_split_specs_join_on_the_gateway_uuid():
    """id ЖК на шлюзе — UUID (по нему же валидируется path-параметр), поэтому
    дробление обязано брать `id`, а не выдуманный `uuid`."""
    hc = _spec("housing_complexes")
    assert hc.id_field == "id"
    for key in ("apartments_estates", "housing_complex_object_types"):
        spec = _spec(key)
        assert spec.split_values_from == "housing_complexes"
        assert spec.split_values_field == "id"
        assert "{value}" in spec.split_url_template, f"{key}: шаблон без подстановки"


def test_estates_spec_reads_the_payload_the_endpoint_returns():
    """show-apartments-data отдаёт {total_apartments, estates: []} — список
    лежит в `estates`, а не в `data` (дефолт), иначе парсер молча даёт 0 строк."""
    spec = _spec("apartments_estates")
    assert list(spec.data_path) == ["estates"]
    assert spec.preprocess == "extract_estates"
    rows = src.PREPROCESSORS["extract_estates"](
        {"total_apartments": 14,
         "estates": [{"estate_id": "e1", "dom_number": "1", "address": "X"}]},
        "32edb9c3-b1ec-4f1e-ae9b-4a84ac6c073d")
    assert rows[0]["housing_complex_id"] == "32edb9c3-b1ec-4f1e-ae9b-4a84ac6c073d"
    assert rows[0]["estate_id"] == "e1"


def test_object_types_are_stamped_with_their_complex():
    spec = _spec("housing_complex_object_types")
    assert list(spec.data_path) == ["data"]
    assert spec.split_stamp_field == "housing_complex_id"
    assert list(spec.unique_key) == ["id", "housing_complex_id"], (
        "один и тот же тип объекта встречается в нескольких ЖК — без составного "
        "ключа дедуп схлопнет их в одну строку")


def test_tariff_cards_stay_disabled_without_a_cabinet_token(clean_env):
    """Единственное, что анонимно закрыто (401): включаём это только вместе с
    токеном, иначе прогон ловит шторм 401 на пустом месте."""
    spec = _spec("tariffs")
    assert spec.enabled is False
    assert GATEWAY in spec.resolved_url({})


def test_legacy_portal_specs_are_disabled_not_deleted():
    """Ключи портала нужны downstream (витрина, кросс-проверки) — значит их
    нельзя вычёркивать, только выключать."""
    registry_dir = Path(src.__file__).parent.parent.parent / "config" / "sources"
    legacy = json.loads((registry_dir / "redcat_estate.json").read_text(encoding="utf-8"))
    entries = legacy["sources"] if isinstance(legacy, dict) else legacy
    disabled = {s["key"] for s in entries if s.get("enabled") is False}
    assert {"housing_complexes", "apartments", "apartments_estates"} <= disabled
    # и ни один выключенный ключ не остаётся единственным носителем: шлюз
    # перекрывает их своими спеками
    for key in ("housing_complexes", "apartments", "apartments_estates"):
        assert _spec(key).auth_realm == "cabinet", f"{key}: шлюз не перекрыл портал"


def test_headers_helper_routes_by_realm(clean_env):
    """`_auth_headers` решает, какие секреты едут в запрос: для realm
    "cabinet" — только шлюзовые, для портала — прежний Bearer."""
    _set_creds(clean_env.monkeypatch)
    cab = _auth_headers(_spec("housing_complexes"), FAKE_PORTAL_TOKEN)
    assert cab["X-Tenant-Id"] and FAKE_PORTAL_TOKEN not in json.dumps(cab)
    assert cab["Authorization"] == f"Bearer {FAKE_CABINET_TOKEN}", (
        "шлюз должен авторизоваться своим ключом, а не чужим")
    portal_spec = SimpleNamespace(auth_realm="", external=False,
                                  url="https://api.redcat.ai/api/v1/estate/regulations")
    assert _auth_headers(portal_spec, FAKE_PORTAL_TOKEN,
                         portal_spec.url)["Authorization"] == f"Bearer {FAKE_PORTAL_TOKEN}"


def test_portal_token_never_leaves_to_foreign_hosts(clean_env):
    """Чужой домен не должен получать ключ к нашим данным: раньше внешний
    источник в обходе дробления уносил `Authorization: Bearer <REDCAT_TOKEN>`
    на партнёрский API, где его никто не просил."""
    from redcat.collection.scrape_token import portal_host
    assert portal_host("https://api.redcat.ai/api/v1/estate/regulations")
    assert not portal_host("https://gw.app.redcat-infra.ru/api/v1/estate/x")
    assert not portal_host("https://developer.a101-is.ru/site/api")
    assert not portal_host("https://api.redcat.ai.evil.example/x")
    assert not portal_host("") and not portal_host(None)

    partner = SimpleNamespace(auth_realm="", external=True,
                              url="https://developer.a101-is.ru/site/api/flats")
    h = _auth_headers(partner, FAKE_PORTAL_TOKEN, partner.url)
    assert "Authorization" not in json.dumps(h) and h["Accept"]
    # адрес самого портала по-прежнему получает Bearer
    portal = SimpleNamespace(auth_realm="", external=False,
                             url="https://api.redcat.ai/api/v1/estate/regulations")
    assert _auth_headers(portal, FAKE_PORTAL_TOKEN, portal.url)["Authorization"] == \
        f"Bearer {FAKE_PORTAL_TOKEN}"


def test_scraper_does_not_need_a_portal_token_for_the_gateway(clean_env):
    """Без `REDCAT_TOKEN` сбор ЖК обязан идти: токен портала шлюзу не нужен.

    Тут важнее всего `plan_run()` — он решает, потребовать ли токен. Старые
    портал-спеки выключены, но `all_sources()` подтягивает их как родителей
    дробления (`regions` для ЖК), и если прогон считает такую спеку живым
    источником портала, сбор ЖК падает с «нужен токен» в день, когда
    `REDCAT_TOKEN` истёк.
    """
    from redcat.collection.redcat_scraper import plan_run

    assert os.environ.get("REDCAT_TOKEN") is None
    plan = plan_run(src.all_sources())
    assert plan["portal"] == [], (
        "в активном прогоне остался портал-источник — он потребует мёртвый "
        "REDCAT_TOKEN")
    assert "regions" in plan["parked"]
    assert {s.key for s in plan["cabinet"]} >= {
        "housing_complexes", "apartments_estates", "housing_complex_object_types"}
    assert "regions" not in {s.key for s in plan["specs"]}

    text = (Path(__file__).resolve().parent.parent / "redcat" / "collection" /
            "redcat_scraper.py").read_text(encoding="utf-8")
    assert "cabinet_auth.session()" in text
    assert "cabinet_auth.ensure_login()" not in text, (
        "сборщик снова зовёт удалённый вход в CRM ради шлюза")


# ──────────────────────────────────────────────────────────────
#  ЭКРАН CRM
# ──────────────────────────────────────────────────────────────
def test_diagnostics_survive_without_a_portal_token(clean_env, monkeypatch):
    """`--diagnose` ЖК-прогона не обязан умирать из-за ключа портала.

    Разница с живым портал-источником принципиальная: там без токена собирать
    нечего, и отказ честен, а припаркованные спеки (`regions`) диагностируют
    именно затем, чтобы показать — ручка мертва. Поэтому мягкий вариант
    сессии возвращает запрос без `Authorization`, а жёсткий по-прежнему
    отказывается идти.
    """
    from redcat.collection import scrape_cli

    def no_token(_cli):
        raise SystemExit(1)

    monkeypatch.setattr(scrape_cli, "resolve_token", no_token)
    soft = scrape_cli._portal_session_soft(None)
    assert "Authorization" not in soft.headers
    assert soft.headers.get("Accept") == "application/json"
    with pytest.raises(SystemExit):
        scrape_cli._portal_session(None)


def test_status_reports_the_gateway_contour(clean_env):
    st = web_routes_crm.status()
    cab = st["cabinet"]
    assert cab["base"].endswith(GATEWAY)
    assert cab["source"] in ("anonymous", "cabinet")
    assert st["counts"]["cabinet"] >= len(GW_KEYS)


def test_saving_gateway_keys_does_not_require_a_crm_login(clean_env):
    """Раньше без логина CRM сохранение блокировалось; теперь ЖК анонимные, и
    пустые CRM-поля — это состояние экрана, а не ошибка записи."""
    empty = web_routes_crm.save({"login": "", "password": "", "base": "",
                                 "tenant": "", "cabinetToken": "",
                                 "cabinetTenant": ""})
    assert empty["ok"] is True
    assert "анонимно" in empty["note"], (
        "экран обязан честно сказать, что без ключей открыто только ЖК-направление")

    d = web_routes_crm.save({"cabinetTenant": "ru-redcat",
                             "cabinetToken": FAKE_CABINET_TOKEN})
    assert d["ok"] is True
    assert clean_env.saved[cabinet_auth.KEY_TOKEN] == FAKE_CABINET_TOKEN
    assert FAKE_CABINET_TOKEN not in json.dumps(d, ensure_ascii=False)

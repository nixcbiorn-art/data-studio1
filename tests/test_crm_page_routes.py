"""Экран CRM (/crm.html): маршруты, навигация и маска секретов.

Проверки три, все — про то, что без теста видно было бы только в браузере:

1. каждый `/api/…`, который зовёт страница, реально обслуживается
   диспетчером (опечатка в имени маршрута = молчащая панель);
2. страница подключена к общей навигации и подключает её сама;
3. ни пароля, ни токена наружу страница не отдаёт: в ответах только
   замаскированный вид, а разрешение на POST по-прежнему ограничено
   одним адресом входа.

Побочных эффектов нет: кэш токена, .env и база уходят в tmp_path, запуск
дочерних процессов подменён заглушкой, а вход без учётных данных падает на
проверке ключей — до сети дело не доходит.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcat.collection import crm_auth
from redcat.core import api_guard, runner
from redcat.web import web_handler, web_routes_crm, web_runners

PAGE = Path(web_handler.__file__).parent / "static" / "crm.html"

FAKE_JWT = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
            ".eyJzdWIiOiIxIn0.ZGV2LW5vdC1hLXJlYWwtdG9rZW4")
SECRET_PASSWORD = "супер-секрет-тест"


class _Route(web_handler.Handler):
    """Заглушка HTTP-слоя: ловим payload или текст ошибки и статус."""

    def __init__(self):
        self.payload = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


class _FakeRunner:
    """Ни одного дочернего процесса из теста."""

    def __init__(self):
        self.started = []

    def start(self, *args, **kwargs):
        self.started.append(args)
        return {"ok": True}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    for key in ("REDCAT_CRM_LOGIN", "REDCAT_CRM_PASSWORD",
                "REDCAT_CRM_BASE", "REDCAT_CRM_TENANT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(crm_auth, "CACHE_FILE", tmp_path / ".crm_token.json")
    monkeypatch.setattr(web_routes_crm, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(web_routes_crm, "DATA_DB", tmp_path / "redcat_data.db")
    monkeypatch.setattr(web_routes_crm, "read_env", lambda: {})
    saved: dict = {}
    monkeypatch.setattr(web_routes_crm, "upsert_env",
                        lambda updates: saved.update(updates) or dict(updates))
    fake = _FakeRunner()
    monkeypatch.setattr(web_runners, "TOOLS_RUNNER", fake)
    monkeypatch.setattr(web_runners.RUNNER, "start", fake.start)
    return SimpleNamespace(fake=fake, saved=saved, tmp=tmp_path,
                           monkeypatch=monkeypatch)


def _calls_in_page():
    """(verb, route) по месту вызова: getJSON/makeLog — GET, postJSON — POST."""
    text = PAGE.read_text(encoding="utf-8")
    verb_of = {"getJSON": "get", "postJSON": "post"}
    out = {(verb_of[verb], route) for verb, route in re.findall(
        r'(getJSON|postJSON)\("/api/([a-z][a-z0-9_]*)', text)}
    # журналы подключаются адресом-переменной: makeLog("/api/run", ...)
    out |= {("get", route) for route in re.findall(
        r'makeLog\("/api/([a-z][a-z0-9_]*)', text)}
    return out


def test_every_route_the_page_calls_is_served(sandbox):
    calls = _calls_in_page()
    # страница обязана звать свои маршруты, иначе тест ничего не проверяет
    routes = {route for _, route in calls}
    assert {"crm_status", "crm_probes", "crm_save", "crm_login",
            "crm_clear", "crm_probe"} <= routes, routes
    assert {("get", "run"), ("get", "tool_state")} <= calls, calls
    unknown = []
    for verb, route in sorted(calls):
        r = _Route()
        if verb == "get":
            r._api_get(route, {})
        else:
            r._api_post(route, {})
        # «маршрут существует» = диспетчер не ответил «Неизвестный
        # маршрут». Валидационное 400 на пустом теле — тоже ответ.
        if r.error and "Неизвестный маршрут" in r.error:
            unknown.append(f"{verb}(\"{route}\") → {r.error}")
    assert not unknown, "страница зовёт маршруты, которых нет:\n" + "\n".join(unknown)
    assert sandbox.saved == {}, "проверка маршрутов не должна ничего писать в .env"


def test_the_page_does_not_call_write_routes_of_its_own():
    """POST на этом экране бывает двух видов: локальный и вход CRM."""
    for verb, route in _calls_in_page():
        if verb != "post":
            continue
        assert route.startswith(("crm_", "run_")), f"чужой POST-маршрут: {route}"


def test_page_exists_and_loads_shared_nav():
    assert PAGE.is_file(), "страница CRM должна лежать в static/"
    assert '<script src="/_nav.js">' in PAGE.read_text(encoding="utf-8")


def test_shared_nav_links_to_the_page():
    nav = (PAGE.parent / "_nav.js").read_text(encoding="utf-8")
    assert "/crm.html" in nav, "общая навигация не знает про страницу CRM"
    index = (PAGE.parent / "index.html").read_text(encoding="utf-8")
    assert "/crm.html" in index, "из Studio на страницу CRM нет хода"


def test_crm_routes_pass_on_foreign_names():
    """«Не его маршрут» = False: чужие имена не должны уводиться внутрь."""
    r = _Route()
    assert r._api_crm_get("sources", None) is False
    assert r._api_crm_post("token", {}) is False


def test_status_masks_the_token_and_hides_the_password(sandbox):
    crm_auth.save_cache({
        "token": FAKE_JWT, "tenantId": "ru-redcat", "login": "user@example.com",
        "fullName": "Иван Иванов", "expiresAt": 9_999_999_999,
        "base": crm_auth.base_url(), "roles": [{"code": "content_manager"}],
        "permissions": ["a", "b"],
    })
    st = web_routes_crm.status()
    blob = json.dumps(st, ensure_ascii=False)
    assert FAKE_JWT not in blob, "полный токен ушёл в интерфейс"
    assert FAKE_JWT[:24] not in blob, "из ответа торчит кусок токена"
    assert '"password"' not in blob, "в ответе есть поле с паролем"
    assert st["auth"]["token"].startswith(FAKE_JWT[:10])
    assert st["auth"]["usable"] is True
    # токен в кэше есть, а пароля в .env нет — страница различает эти случаи
    assert st["env"]["hasPassword"] is False


def test_save_never_echoes_the_password(sandbox):
    d = web_routes_crm.save({"login": "user@example.com",
                             "password": SECRET_PASSWORD,
                             "base": "https://crm.redcat.ai", "tenant": ""})
    assert d["ok"] is True
    assert SECRET_PASSWORD not in json.dumps(d, ensure_ascii=False)
    assert d["hasPassword"] is True
    assert sandbox.saved["REDCAT_CRM_PASSWORD"] == SECRET_PASSWORD
    # пустое поле пароля = «не менять»: старый ключ не затирается
    sandbox.saved.clear()
    web_routes_crm.save({"login": "", "password": "", "base": "", "tenant": "x"})
    assert "REDCAT_CRM_PASSWORD" not in sandbox.saved
    assert "REDCAT_CRM_LOGIN" not in sandbox.saved
    bad = web_routes_crm.save({"login": "", "base": "не-адрес"})
    assert bad["ok"] is False and SECRET_PASSWORD not in str(bad)


def test_base_url_is_validated_before_it_reaches_the_guard():
    """Адрес входа = base + /v1/auth/password — в base не должно быть пути."""
    for bad in ("crm.redcat.ai", "https://", "https://x@crm.redcat.ai",
                "https://crm.redcat.ai/v1/auth", "ftp://crm.redcat.ai"):
        with pytest.raises(web_routes_crm.CrmEnvError):
            web_routes_crm.normalize_base(bad)
    assert web_routes_crm.normalize_base("https://crm.redcat.ai/") == "https://crm.redcat.ai"


def test_probe_button_uses_a_registered_live_tool(sandbox):
    tool = next(t for t in web_runners.TOOLS if t["key"] == "crm_probe")
    assert runner.script_path(tool["script"]).exists(), "кнопка без скрипта"
    d = web_routes_crm.probe_tool({"only": ["tasks", "housing_complexes"]})
    assert d["ok"] is True
    args = sandbox.fake.started[-1][0]["args"]
    assert args[:1] == ["--probe"] and "--only" in args
    bad = web_routes_crm.probe_tool({"only": ["нет-такой-ручки"]})
    assert bad["ok"] is False


def test_probe_keys_are_taken_from_the_cli_not_from_the_browser():
    known = {p["key"] for p in web_routes_crm.probes()}
    assert {"tasks", "housing_complexes", "pulse"} <= known
    assert all(p["url"].startswith("/api/") for p in web_routes_crm.probes())


def test_login_without_credentials_fails_before_any_network(sandbox):
    d = web_routes_crm.login_now({"force": True})
    assert d["ok"] is False
    assert "REDCAT_CRM_LOGIN" in d["error"]


def test_env_file_wins_over_the_process(sandbox):
    sandbox.monkeypatch.setattr(web_routes_crm, "read_env",
                                lambda: {"REDCAT_CRM_LOGIN": "из-файла@example.com"})
    web_routes_crm.push_to_process(web_routes_crm.env_values())
    assert os.environ["REDCAT_CRM_LOGIN"] == "из-файла@example.com"
    # ключа нет в файле -> в процессе он тоже гаснет, «призрачных» значений нет
    web_routes_crm.push_to_process({"REDCAT_CRM_LOGIN": ""})
    assert "REDCAT_CRM_LOGIN" not in os.environ


def test_clear_removes_the_cached_token(sandbox):
    crm_auth.save_cache({"token": FAKE_JWT, "expiresAt": 9_999_999_999})
    assert web_routes_crm.clear_cache()["removed"] is True
    assert not crm_auth.CACHE_FILE.exists()


def test_the_one_allowed_post_stays_the_login_endpoint(sandbox):
    """Страница не расширяет права: POST разрешён ровно адресу входа."""
    login_url = web_routes_crm.status()["loginUrl"]
    assert login_url == "https://crm.redcat.ai/v1/auth/password"
    assert "crm.redcat.ai|/v1/auth/password" in api_guard.login_endpoints()
    for blocked in ("https://crm.redcat.ai/api/tasks",
                    "https://crm.redcat.ai/v1/auth/password/extra",
                    "https://evil.example.com/v1/auth/password"):
        with pytest.raises(api_guard.WriteRequestBlocked):
            api_guard.check_method("POST", blocked)
    assert api_guard.check_method("GET", "https://crm.redcat.ai/api/tasks") == "GET"


def test_page_promises_nothing_it_does_not_do():
    """Ни обещаний что-то писать в CRM, ни «показать токен» на этом экране."""
    text = PAGE.read_text(encoding="utf-8")
    for forbidden in ("REDCAT_TOKEN", 'method: "PUT"', 'method: "DELETE"',
                      "showToken", "password: d.env.password"):
        assert forbidden not in text, f"на экране лишнее: {forbidden}"
    assert "type=\"password\"" in text, "поле пароля должно быть скрытым"


def _spec(key, realm, parent="", deps=()):
    return SimpleNamespace(key=key, title=key.upper(), url="https://gw/x",
                           auth_realm=realm, enabled=True,
                           depends_on=list(deps), split_values_from=parent,
                           external=False)


def test_sources_list_shows_split_parent(tmp_path, monkeypatch):
    """«зависит от» на экране учитывает дробление, а не только depends_on.

    Квартиры, корпуса и типы объектов берут значения фильтра из справочника ЖК
    (`split_values_from`), тогда как `depends_on` у них пустой. Без этой связи
    отметку «ЖК» можно снять — и получить пропущенный источник вместо сбора.
    """
    import redcat.web.web_data as web_data
    specs = {
        "housing_complexes": _spec("housing_complexes", "cabinet", "regions"),
        "apartments": _spec("apartments", "cabinet", "housing_complexes"),
        "tariffs": _spec("tariffs", "crm", "housing_complexes", deps=["clients"]),
        "housing_complex_object_types": _spec(
            "housing_complex_object_types", "cabinet",
            "housing_complex_object_types"),          # сам на себя
        "regions": _spec("regions", ""),              # портал — не сюда
        "fsk_apartments": SimpleNamespace(
            key="fsk_apartments", title="ФСК", url="https://fsk/x",
            auth_realm="cabinet", enabled=True, depends_on=[],
            split_values_from="", external=True),      # внешняя площадка
    }
    monkeypatch.setattr(web_data, "load_specs", lambda: specs)
    monkeypatch.setattr(web_routes_crm, "row_count", lambda table: 7)

    got = {s["key"]: s for s in web_routes_crm.sources()}
    assert set(got) == {"housing_complexes", "apartments", "tariffs",
                        "housing_complex_object_types"}
    assert got["apartments"]["dependsOn"] == ["housing_complexes"]
    assert got["tariffs"]["dependsOn"] == ["clients", "housing_complexes"]
    # сам на себя ссылкой вешать нельзя — иначе «зависит от apartments»
    assert got["housing_complex_object_types"]["dependsOn"] == []
    assert got["apartments"]["rows"] == 7

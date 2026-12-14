"""CLI-обвязка проб CRM (`redcat.tools.crm_login --probe`).

Ручки в списке `PROBES` — то, чем описываются CRM-источники в
`config/sources/`: без снятой формы ответа `data_path`, `total_path` и имя
параметра страницы приходится угадывать, а угаданная пагинация означает
молча собранный первый страницу вместо всего фида. Здесь три проверки ровно
про то, как этим списком пользуются из командной строки — наружу ничего не
идёт, `crm_auth.get_json` подменён заглушкой.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from redcat.collection import crm_auth           # noqa: E402
from redcat.tools import crm_login               # noqa: E402


class _FakeCrm:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def get_json(self, url, sess=None, **kw):
        self.calls.append(url)
        return self.responses.get(url, {"data": [], "meta": {"total": 0,
                                                              "last_page": 1}})


@pytest.fixture
def fake_crm(monkeypatch):
    def install(responses=None):
        fake = _FakeCrm(responses)
        monkeypatch.setattr(crm_auth, "session", lambda **kw: object())
        monkeypatch.setattr(crm_auth, "login", lambda **kw: {"token": "x"})
        monkeypatch.setattr(crm_auth, "status", lambda *a, **k: {
            "fullName": "Тест", "tenantId": "ru-redcat",
            "token": "маска", "expiresAt": "когда-нибудь"})
        monkeypatch.setattr(crm_auth, "get_json", fake.get_json)
        return fake
    return install


def test_probe_only_selects_the_named_handles(fake_crm):
    fake = fake_crm()
    rc = crm_login.probe(only=["tasks", "tasks_counters"])
    assert rc == 0
    assert fake.calls == ["/api/tasks?scope=mine&status=open&page=1",
                          "/api/tasks/counters"], \
        "--probe --only должен брать ровно выбранные ручки, в порядке списка"


def test_cli_probe_with_only_does_not_just_print_the_list(fake_crm, capsys):
    """`--probe --only tasks` из докстринга обещает пробу, а не список ручек."""
    fake = fake_crm()
    rc = crm_login.main(["--probe", "--only", "suppliers"])
    out = capsys.readouterr().out
    assert rc == 0
    assert fake.calls == ["/api/suppliers?page=1"]
    assert "Ручки для --probe" not in out


def test_probe_unknown_key_is_loud(fake_crm, capsys):
    """Опечатка в --only не должна выглядеть как «пробег сходил, данных нет»."""
    fake = fake_crm()
    rc = crm_login.probe(only=["znachkov"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "Ни одна ручка не выбрана" in out
    assert "housing_complexes" in out, "надо перечислить доступные ключи"
    assert fake.calls == []


def test_probe_by_url_ignores_the_preset_list(fake_crm):
    fake = fake_crm()
    crm_login.probe(paths=["/api/tasks?scope=all&page=1"])
    assert fake.calls == ["/api/tasks?scope=all&page=1"]

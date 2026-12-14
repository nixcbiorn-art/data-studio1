"""Регрессии инварианта «только чтение» после цикла правок 2026-10:

- обход через транспорт Session.send(prepared) — раньше POST уходил в сеть;
- доверенный хост: разрешён только POST, PUT/PATCH/DELETE блокируются;
- статус-строка guard'а честно отражает оба слоя патча requests.
"""
import pytest

from redcat.core import api_guard


def test_trusted_host_post_allowed_put_blocked():
    tg = "https://api.telegram.org/bot123:abc/sendMessage"
    assert api_guard.check_method("POST", tg) == "POST"
    for m in ("PUT", "PATCH", "DELETE"):
        with pytest.raises(api_guard.WriteRequestBlocked):
            api_guard.check_method(m, tg)
    # поддомен telegram.org тоже «доверенный», но не для PUT
    with pytest.raises(api_guard.WriteRequestBlocked):
        api_guard.check_method("DELETE", "https://cdn.telegram.org/x")


def test_session_send_bypass_is_blocked():
    """session.send(prepared) без session.request не должен дойти до сети."""
    requests = pytest.importorskip("requests")
    api_guard.install()
    guarded = getattr(requests.sessions.Session.send, "_redcat_guarded", False)
    assert guarded, "Session.send не патчится — guard обходится на транспорте"
    session = requests.Session()
    prepared = requests.Request(
        "POST", "https://api.redcat.ai/api/v1/objects", json={"x": 1}).prepare()
    with pytest.raises(api_guard.WriteRequestBlocked):
        session.send(prepared)


def test_status_text_reports_requests_only_when_both_layers():
    requests = pytest.importorskip("requests")
    api_guard.install()
    text = api_guard.status_text()
    # если оба слоя на месте — без «(!)»; снять патч локально не можем,
    # поэтому проверяем только согласованность флагов со строкой
    both = (getattr(requests.sessions.Session.request, "_redcat_guarded", False)
            and getattr(requests.sessions.Session.send, "_redcat_guarded", False))
    assert ("requests" in text) and (("requests(!)" in text) != both)

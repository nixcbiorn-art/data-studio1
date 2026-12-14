"""Сканер источников: поток, честные ошибки и отсутствие записи.

Проверяем главное обещание раздела: каждый источник отдаётся сразу, как
готов (а не пачкой в конце), ошибка одного не съедает соседей, «не найден»
и «остановлено» называются, превью обрезается, но счётчики остаются
полными. Сеть и нормализация подменены: тест не ходит наружу.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from redcat.web import web_scan_sources as wss


# ────────────────────────────────────────────────────────────────
#  окружение
# ────────────────────────────────────────────────────────────────
def _spec(key, **kw):
    base = dict(key=key, title=key.upper(), external=True, auth_realm="",
                fetch_mode="http", split_param="", split_url_template="",
                split_values_from="", split_values_field="", concurrency=1,
                id_field="id", unique_key=())
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _clean_globals():
    with wss._lock:
        wss._jobs.clear()
        wss._running = False
    wss._stop.clear()
    yield
    wss._stop.set()
    with wss._lock:
        wss._jobs.clear()
        wss._running = False
    wss._stop.clear()


@pytest.fixture
def env(monkeypatch):
    holder = SimpleNamespace(specs={}, parked={}, published=[], collect=None)
    monkeypatch.setattr(wss, "_load_specs", lambda: holder.specs)
    # Каталог выключенных читается из настоящего реестра — в тесте его
    # подменяем, иначе прогон трогал бы config/sources рабочей папки.
    monkeypatch.setattr(wss, "_load_all_specs", lambda: holder.parked)
    monkeypatch.setattr(wss, "_env_params", lambda: {})
    monkeypatch.setattr(wss, "_build_access", lambda chosen: {
        "external": object(), "portal": None, "cabinet": None, "crm": None,
        "token": "", "crm_token": "", "errors": {}})
    monkeypatch.setattr(wss, "_normalize",
                        lambda rows, spec: [dict(r) for r in rows])
    monkeypatch.setattr(wss, "_dedup", lambda rows, spec: (rows, 0, []))

    def _collect(spec, session, token, params, collected):
        return holder.collect(spec, collected)

    monkeypatch.setattr(wss, "_collect_source", _collect)
    monkeypatch.setattr(wss, "publish",
                        lambda etype, data: holder.published.append((etype, data)))
    return holder


def _wait_done(job, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        res = wss.job_result(job)
        if res["state"] != "running":
            return res
        time.sleep(0.02)
    raise AssertionError("сканер не закончил за отведённое время")


def _source_events(result, key):
    return [e["data"] for e in result["events"]
            if e["type"] == "scan:source" and e["data"].get("key") == key]


# ────────────────────────────────────────────────────────────────
#  поток
# ────────────────────────────────────────────────────────────────
def test_source_is_streamed_before_the_whole_scan_finishes(env):
    """Источник «a» обязан появиться, пока «b» ещё висит на запросе."""
    gate = threading.Event()
    env.specs = {"a": _spec("a"), "b": _spec("b")}

    def collect(spec, collected):
        if spec.key == "b":
            gate.wait(5)
        return [{"id": spec.key}], False, 1

    env.collect = collect
    started = wss.start_job({"sources": ["a", "b"], "preview": 5, "workers": 2})
    assert started["ok"] is True

    end = time.time() + 5
    while time.time() < end:
        res = wss.job_result(started["job"])
        if _source_events(res, "a"):
            break
        time.sleep(0.02)
    else:
        raise AssertionError("событие по «a» не пришло, пока «b» ещё ждал")

    mid = wss.job_result(started["job"])
    assert mid["state"] == "running", "скан не должен был закончиться"
    assert _source_events(mid, "b") == []

    gate.set()
    done = _wait_done(started["job"])
    assert done["state"] == "done"
    assert done["counts"]["done"] == 2
    types = [e["type"] for e in done["events"]]
    assert types[0] == "scan:start"
    assert types[-1] == "scan:done"
    assert env.published and env.published[0][0] == "scan:start"


def test_parent_rows_reach_split_child(env):
    """Дочерний источник получает сырые строки родителя (дробление)."""
    env.specs = {
        "regions": _spec("regions"),
        "apartments": _spec("apartments", split_param="region",
                            split_values_from="regions"),
    }
    seen = {}

    def collect(spec, collected):
        if spec.key == "apartments":
            seen["parent"] = list(collected.get("regions") or [])
        return [{"id": spec.key}], False, 1

    env.collect = collect
    res = _wait_done(wss.start_job({"sources": ["regions", "apartments"],
                                    "preview": 1, "workers": 2})["job"])
    assert res["state"] == "done"
    assert seen["parent"] == [{"id": "regions"}]


# ────────────────────────────────────────────────────────────────
#  честность ошибок
# ────────────────────────────────────────────────────────────────
def test_unknown_source_is_named_not_skipped_silently(env):
    env.specs = {}
    res = _wait_done(wss.start_job({"sources": ["ghost"]})["job"])
    ghost = res["sources"]["ghost"]
    assert ghost["state"] == "failed"
    assert "не найден" in ghost["error"]
    assert _source_events(res, "ghost"), "о пропаже обязано быть событие"


def test_one_failure_does_not_eat_neighbours(env):
    env.specs = {"good": _spec("good"), "bad": _spec("bad")}

    def collect(spec, collected):
        if spec.key == "bad":
            raise TimeoutError("read timed out")
        return [{"id": 1}], False, 1

    env.collect = collect
    res = _wait_done(wss.start_job({"sources": ["good", "bad"],
                                    "workers": 2})["job"])
    assert res["state"] == "done"
    assert res["sources"]["good"]["state"] == "done"
    assert res["sources"]["bad"]["state"] == "failed"
    assert "TimeoutError" in res["sources"]["bad"]["error"]
    assert "read timed out" in res["sources"]["bad"]["error"]


def test_blocked_access_is_explained_not_tried(env):
    """Нет токена портала — источник не должен «молча пустеть»."""
    env.specs = {"portal": _spec("portal", external=False)}
    called = []
    env.collect = lambda spec, collected: (called.append(spec.key),
                                           [{"id": 1}], False, 1)[1:]
    res = _wait_done(wss.start_job({"sources": ["portal"]})["job"])
    src = res["sources"]["portal"]
    assert src["state"] == "failed"
    assert "не проверен" in src["error"]
    assert "токен" in src["error"]
    assert called == [], "без доступа сеть трогать нельзя"


# ────────────────────────────────────────────────────────────────
#  превью и счётчики
# ────────────────────────────────────────────────────────────────
def test_preview_is_trimmed_but_counts_stay_full(env):
    env.specs = {"feed": _spec("feed")}
    rows = [{"id": i, "price": float("nan") if i == 0 else i} for i in range(5)]
    env.collect = lambda spec, collected: (rows, False, 5)

    res = _wait_done(wss.start_job({"sources": ["feed"], "preview": 2})["job"])
    ev = _source_events(res, "feed")[0]
    assert ev["state"] == "done"
    assert ev["collected"] == 5
    assert len(ev["preview"]) == 2, "предпросмотр обязан обрезаться"
    assert "первые 2 из 5" in ev["preview_note"]
    assert ev["preview"][0]["price"] is None, "NaN не должен ломать JSON"


def test_shortfall_against_total_is_shown(env):
    """5974 заявлено, 5969 собрано — 5 строк не хватает, и это видно.

    Парсер считает неполноту по допуску (у части API total приблизительный),
    поэтому сам он такой промах «собрано». Сканер обязан показать разницу.
    """
    env.specs = {"s": _spec("s")}
    env.collect = lambda spec, collected: ([{"id": 1}] * 4, False, 5)
    res = _wait_done(wss.start_job({"sources": ["s"], "preview": 0})["job"])
    ev = _source_events(res, "s")[0]
    assert ev["state"] == "done"
    assert ev["total"] == 5 and ev["raw"] == 4
    assert ev["gap"] == 1


def test_incomplete_and_empty_are_named(env):
    env.specs = {"inc": _spec("inc"), "empty": _spec("empty")}

    def collect(spec, collected):
        if spec.key == "inc":
            return [{"id": 1}], True, 10
        return [], True, 0

    env.collect = collect
    res = _wait_done(wss.start_job({"sources": ["inc", "empty"],
                                    "workers": 2})["job"])
    assert res["sources"]["inc"]["state"] == "incomplete"
    assert res["sources"]["empty"]["state"] == "empty"
    assert res["sources"]["empty"]["incomplete"] is True


def test_child_of_uncollected_parent_is_incomplete_not_empty(env):
    """Родитель не собрался (total неизвестен): «пусто» — это враньё.

    Именно так выглядели дочерние источники apartments* в живом прогоне:
    родитель отвалился по токену, дочерние вернули ноль строк и были
    посчитаны «пустыми», будто данных нет.
    """
    env.specs = {"apartments": _spec("apartments", split_param="region",
                                     split_values_from="regions")}
    env.collect = lambda spec, collected: ([], True, None)

    res = _wait_done(wss.start_job({"sources": ["apartments"]})["job"])
    src = res["sources"]["apartments"]
    assert src["state"] == "incomplete"
    assert "родительск" in src["note"]


def test_disabled_source_is_skipped_not_missing(env):
    """enabled: false — описание в каталоге есть, но в сбор не входит."""
    env.specs = {"live": _spec("live")}
    env.parked = {"live": _spec("live"),
                  "parked": _spec("parked", enabled=False)}
    env.collect = lambda spec, collected: ([{"id": 1}], False, 1)

    res = _wait_done(wss.start_job({"sources": ["live", "parked"]})["job"])
    parked = res["sources"]["parked"]
    assert parked["state"] == "skipped"
    assert "enabled: false" in parked["note"]
    assert "error" not in parked
    assert res["sources"]["live"]["state"] == "done"

    start = [e["data"] for e in res["events"] if e["type"] == "scan:start"][0]
    assert start["requested"] == 2, "сумма состояний должна сходиться с запросом"
    assert start["sources"] == ["live"]
    assert start["disabled"] == ["parked"]


def test_unknown_but_not_parked_stays_failed(env):
    """Выключенность не «прощает» действительно пропавший ключ."""
    env.specs = {}
    env.parked = {}
    res = _wait_done(wss.start_job({"sources": ["ghost"]})["job"])
    assert res["sources"]["ghost"]["state"] == "failed"


def test_everything_disabled_finishes_without_network(env):
    env.specs = {}
    env.parked = {"parked": _spec("parked", enabled=False)}
    called = []
    env.collect = lambda spec, collected: called.append(spec.key) or ([], False, 0)
    res = _wait_done(wss.start_job({"sources": ["parked"]})["job"])
    assert res["state"] == "done"
    assert res["counts"]["skipped"] == 1
    assert called == []


# ────────────────────────────────────────────────────────────────
#  слот и остановка
# ────────────────────────────────────────────────────────────────
def test_second_start_is_busy(env):
    gate = threading.Event()
    env.specs = {"slow": _spec("slow")}
    env.collect = lambda spec, collected: (gate.wait(5), ([{"id": 1}], False, 1))[1]
    first = wss.start_job({"sources": ["slow"]})
    assert first["ok"] is True
    try:
        second = wss.start_job({"sources": ["slow"]})
        assert second["ok"] is False and second.get("busy") is True
    finally:
        gate.set()
        _wait_done(first["job"])


def test_stop_marks_sources_that_were_not_started(env):
    gate = threading.Event()
    started = threading.Event()
    env.specs = {"a": _spec("a"), "b": _spec("b")}

    def collect(spec, collected):
        if spec.key == "a":
            started.set()
            gate.wait(5)
        return [{"id": spec.key}], False, 1

    env.collect = collect
    job = wss.start_job({"sources": ["a", "b"], "workers": 1})["job"]
    assert started.wait(5), "источник «a» не начал собираться"
    assert wss.stop_job()["ok"] is True
    gate.set()
    res = _wait_done(job)
    assert res["state"] == "stopped"
    assert res["sources"]["a"]["state"] == "done"
    assert res["sources"]["b"]["state"] == "skipped"
    types = [e["type"] for e in res["events"]]
    assert "scan:stopped" in types
    note = [e["data"] for e in res["events"] if e["type"] == "scan:stopped"][0]
    assert "между источниками" in note["note"]


def test_stop_without_run_is_not_a_pretend_success():
    res = wss.stop_job()
    assert res["ok"] is False and "не запущен" in res["error"]


# ────────────────────────────────────────────────────────────────
#  опрос
# ────────────────────────────────────────────────────────────────
def test_result_since_returns_only_new_events(env):
    env.specs = {"s": _spec("s")}
    env.collect = lambda spec, collected: ([{"id": 1}], False, 1)
    job = wss.start_job({"sources": ["s"]})["job"]
    full = _wait_done(job)
    assert full["next"] == len(full["events"])

    last = full["events"][-1]["seq"]
    only_last = wss.job_result(job, since=last - 1)
    assert [e["seq"] for e in only_last["events"]] == [last]
    assert only_last["state"] == full["state"]

    nothing = wss.job_result(job, since=last)
    assert nothing["events"] == []


def test_empty_start_is_rejected():
    res = wss.start_job({"sources": []})
    assert res["ok"] is False and "Не выбран" in res["error"]


def test_job_result_without_job_returns_last_run(env):
    env.specs = {"s": _spec("s")}
    env.collect = lambda spec, collected: ([{"id": 1}], False, 1)
    job = wss.start_job({"sources": ["s"]})["job"]
    _wait_done(job)
    last = wss.job_result("")
    assert last["job"] == job


# ────────────────────────────────────────────────────────────────
#  расписание
# ────────────────────────────────────────────────────────────────
def test_start_all_takes_the_whole_catalog(env):
    """Расписание проверяет каталог на момент запуска, а не список из UI."""
    env.specs = {"a": _spec("a"), "b": _spec("b")}
    env.collect = lambda spec, collected: ([{"id": 1}], False, 1)

    res = wss.start_all({"preview": 3})
    assert res["ok"] is True
    done = _wait_done(res["job"])
    assert done["state"] == "done"
    assert done["params"]["sources"] == ["a", "b"]
    assert done["params"]["preview"] == 3
    assert done["counts"]["done"] == 2


def test_start_all_with_empty_catalog_is_an_honest_error(env):
    res = wss.start_all()
    assert res["ok"] is False
    assert "источника" in res["error"]


def test_run_scheduled_returns_compact_result(env):
    env.specs = {"a": _spec("a")}
    env.collect = lambda spec, collected: ([{"id": 1}], False, 1)

    res = wss.run_scheduled(preview=1, workers=1)
    assert res["ok"] is True
    assert res["state"] == "done"
    assert res["sources"] == 1
    assert res["counts"]["done"] == 1
    assert res["started_at"] and res["finished_at"]


def test_run_scheduled_keeps_failed_sources_in_result(env):
    env.specs = {"a": _spec("a"), "bad": _spec("bad")}

    def collect(spec, collected):
        if spec.key == "bad":
            raise TimeoutError("нет связи")
        return [{"id": 1}], False, 1

    env.collect = collect
    res = wss.run_scheduled(preview=0, workers=2)
    assert res["state"] == "done"
    assert res["ok"] is True, "скан дошёл до конца — это не провал задачи"
    assert res["counts"]["failed"] == 1
    assert "1" in res["error"]

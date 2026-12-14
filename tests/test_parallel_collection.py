"""scrape_plan + scrape_pool + scrape_log: параллельный сбор источников.

Пул заменил строгую очередь `for spec in specs`, и вместе с ним в прогон
пришли три новых риска, которые здесь и проверяются:

  1. Порядок зависимостей. Дочерний источник берёт значения дробления из
     уже собранного родителя (`split_values_from` → `collected[parent]`).
     Если parent и child стартуют одновременно, дочерний теряет 1367 ЖК и
     уходит в `split_values_extra` — сбор «проходит» и молча недобирает.
  2. Изоляция отказа. 21.10.2026 `TypeError` в одном источнике убил процесс
     целиком вместе с уже собранными данными, потому что сохранение — шагом
     позже. В пуле это обязательное свойство, а не настройка.
  3. Разделённый вывод. Живой отчёт пишется `print` поверх одной строки;
     четыре источника, перезаписывающие друг друга, — каша.

Реальных запросов нет: `collect_fn` — фейковая функция, которая спит доли
секунды и оставляет следы (поток, порядок, переданный `collected`).
"""
import asyncio
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from redcat.collection import scrape_log, scrape_plan, scrape_pool, scrape_split


def spec(key, **kw):
    """Мини-спек: планировщику нужны только эти поля."""
    base = dict(key=key, split_param="", split_url_template="",
                split_values_from=None, fetch_mode="http")
    base.update(kw)
    return SimpleNamespace(**base)


SPLIT = dict(split_param="filter[housing_complex_id]")


# ──────────────────────────────────────────────────────────────
#  scrape_plan: волны
# ──────────────────────────────────────────────────────────────
def test_parent_is_collected_before_its_children():
    specs = [spec("apartments", **SPLIT, split_values_from="housing_complexes"),
             spec("housing_complexes", **SPLIT, split_values_from="regions"),
             spec("regions")]
    plan = scrape_plan.build_waves(specs)
    levels = plan["levels"]
    assert levels["regions"] < levels["housing_complexes"] < levels["apartments"]
    assert plan["depth"] == 3
    assert not plan["warnings"], plan["warnings"]
    # внутри волны порядок = порядок прогона, чтобы вывод был предсказуем
    assert [s.key for s in plan["waves"][0]] == ["regions"]


def test_split_values_from_without_a_split_is_not_a_dependency():
    """Поле осталось от старой формы описания — цепочку строить не на чём."""
    s = spec("dictionary", split_values_from="regions")
    assert scrape_plan.split_parent(s) is None
    plan = scrape_plan.build_waves([s, spec("regions")])
    assert plan["depth"] == 1


def test_absent_parent_is_not_an_error():
    """`--only` и припаркованные справочники: родителя нет в этом прогоне."""
    specs = [spec("apartments", **SPLIT, split_values_from="housing_complexes"),
             spec("regions")]
    plan = scrape_plan.build_waves(specs)
    assert plan["depth"] == 1
    assert {s.key for s in plan["waves"][0]} == {"apartments", "regions"}
    assert plan["deps"] == {}


def test_self_dependency_is_skipped_with_a_warning():
    plan = scrape_plan.build_waves(
        [spec("estates", **SPLIT, split_values_from="estates")])
    assert plan["depth"] == 1
    assert any("дробится сам по себе" in w for w in plan["warnings"])


def test_cycle_becomes_the_last_wave_instead_of_crashing_the_planner():
    """Кольцо a←b←a алгоритм Кана не разберёт — но прогон падать не должен."""
    specs = [spec("a", **SPLIT, split_values_from="b"),
             spec("b", **SPLIT, split_values_from="a"),
             spec("c")]
    plan = scrape_plan.build_waves(specs)
    assert [s.key for s in plan["waves"][0]] == ["c"]
    assert {s.key for s in plan["waves"][-1]} == {"a", "b"}
    assert any("цикл зависимостей" in w for w in plan["warnings"]), plan["warnings"]


def test_browser_specs_stay_in_their_wave_so_children_wait():
    """Playwright едет в отдельном треде, НО волна обязана быть соблюдена.

    Если бы browser-спек «вынимался» из волн, его дочерний источник
    стартовал бы раньше родителя.
    """
    specs = [spec("samolet_apartments", fetch_mode="browser"),
             spec("apartments", **SPLIT, split_values_from="samolet_apartments")]
    plan = scrape_plan.build_waves(specs)
    assert plan["levels"]["samolet_apartments"] < plan["levels"]["apartments"]
    assert [s.key for s in plan["isolated"]] == ["samolet_apartments"]
    assert scrape_plan.is_isolated(specs[0]) and not scrape_plan.is_isolated(specs[1])


# ──────────────────────────────────────────────────────────────
#  scrape_plan: сколько тредов заводить
# ──────────────────────────────────────────────────────────────
def test_single_source_run_gets_a_single_worker():
    """Один источник = ровно старое поведение, без лишнего треда."""
    specs = [spec("regions")]
    plan = scrape_plan.build_waves(specs)
    assert scrape_pool.gather(specs, lambda s, c: ([{"id": 1}], False, None)) \
        ["workers"] == 1
    assert scrape_plan.worker_count(specs, plan["waves"]) == 1


def test_workers_never_exceed_the_widest_wave():
    plan = scrape_plan.build_waves([spec(f"s{i}") for i in range(2)])
    assert scrape_plan.worker_count([spec("x")], plan["waves"], requested=8) == 2


def test_wide_wave_is_clamped_to_the_default():
    specs = [spec(f"s{i}") for i in range(9)]
    plan = scrape_plan.build_waves(specs)
    assert scrape_plan.worker_count(specs, plan["waves"]) \
        == scrape_plan.DEFAULT_SOURCE_WORKERS
    # просить больше, чем есть источников в самой широкой волне, бессмысленно
    assert scrape_plan.worker_count(specs, plan["waves"], requested=99) == 9
    many = [spec(f"s{i}") for i in range(30)]
    assert scrape_plan.worker_count(many, scrape_plan.build_waves(many)["waves"],
                                    requested=99) == scrape_plan.MAX_SOURCE_WORKERS


def test_browser_lane_counts_as_its_own_lane():
    """Волна «Playwright + HTTP» идёт по двум дорожкам, а не в очереди."""
    mixed = [spec("b", fetch_mode="browser"), spec("h")]
    assert scrape_plan.lanes(mixed) == 2
    assert scrape_plan.worker_count(mixed, scrape_plan.build_waves(mixed)["waves"]) == 2
    # только браузеры — дорожка одна, лишних тредов не нужно
    browsers = [spec("b1", fetch_mode="browser"), spec("b2", fetch_mode="browser")]
    assert scrape_plan.worker_count(
        browsers, scrape_plan.build_waves(browsers)["waves"]) == 1


@pytest.mark.parametrize("requested,expected", [
    (1, 1), (2, 2), (3, 3), (12, 3), (0, 1), (-4, 1), ("2", 2), ("abc", 3),
    ("", 3), (None, 3),
])
def test_requested_workers_are_honest_numbers(requested, expected):
    """Широкая волна из трёх источников: больше трёх тредов не нужно."""
    specs = [spec(f"s{i}") for i in range(3)]
    plan = scrape_plan.build_waves(specs)
    assert scrape_plan.worker_count(specs, plan["waves"], requested=requested) \
        == expected


def test_env_var_steers_the_default_when_cli_is_silent(monkeypatch):
    specs = [spec(f"s{i}") for i in range(6)]
    plan = scrape_plan.build_waves(specs)
    monkeypatch.setenv("REDCAT_SOURCE_WORKERS", "2")
    assert scrape_plan.worker_count(specs, plan["waves"]) == 2
    monkeypatch.setenv("REDCAT_SOURCE_WORKERS", "")
    assert scrape_plan.worker_count(specs, plan["waves"]) \
        == scrape_plan.DEFAULT_SOURCE_WORKERS


def test_browser_only_wave_does_not_ask_for_pool_threads():
    """Выделенная дорожка — не слот пула: тред просто простаивал бы."""
    specs = [spec("b1", fetch_mode="browser"), spec("b2", fetch_mode="browser")]
    plan = scrape_plan.build_waves(specs)
    assert scrape_plan.worker_count(specs, plan["waves"]) == 1


# ──────────────────────────────────────────────────────────────
#  scrape_pool: зависимости и публикация собранных строк
# ──────────────────────────────────────────────────────────────
def test_child_collect_fn_receives_the_parents_rows():
    seen = {}

    def collect(s, collected):
        seen[s.key] = {k: list(v) for k, v in collected.items()}
        return [{"id": s.key}], False, None

    specs = [spec("regions"),
             spec("housing_complexes", **SPLIT, split_values_from="regions"),
             spec("apartments", **SPLIT, split_values_from="housing_complexes")]
    out = scrape_pool.gather(specs, collect, workers=4)

    assert seen["regions"] == {}
    assert seen["housing_complexes"] == {"regions": [{"id": "regions"}]}
    assert set(seen["apartments"]) >= {"regions", "housing_complexes"}, seen["apartments"]
    assert out["collected"]["housing_complexes"] == [{"id": "housing_complexes"}]


def test_child_sees_parents_rows_in_sequential_mode_too():
    """`--source-workers 1` обязан сохранить ровно ту же картину зависимостей."""
    seen = {}

    def collect(s, collected):
        seen[s.key] = sorted(collected)
        return [{"id": s.key}], False, None

    specs = [spec("regions"),
             spec("apartments", **SPLIT, split_values_from="regions")]
    out = scrape_pool.gather(specs, collect, workers=1)
    assert seen == {"regions": [], "apartments": ["regions"]}
    assert out["workers"] == 1


def test_broken_parent_does_not_stop_the_child():
    """Родитель упал → дочерний вызывается с пустым collected, как и раньше."""
    seen = {}

    def collect(s, collected):
        if s.key == "regions":
            raise RuntimeError("шлюз отдал 502")
        seen[s.key] = dict(collected)
        return [{"id": 1}], False, None

    out = scrape_pool.gather(
        [spec("regions"), spec("apartments", **SPLIT, split_values_from="regions")],
        collect, workers=2)
    assert seen["apartments"] == {}
    assert out["results"]["regions"]["error"][0] == "fatal"
    assert out["results"]["apartments"]["rows"] == [{"id": 1}]
    assert "regions" not in out["collected"]


def test_gather_returns_every_key_and_the_documented_shape():
    specs = [spec("a"), spec("b"), spec("c")]
    out = scrape_pool.gather(specs, lambda s, c: ([{"k": s.key}], True, 42),
                             workers=3)
    assert set(out) == {"results", "workers", "plan", "collected"}
    assert set(out["results"]) == {"a", "b", "c"}
    assert out["results"]["a"]["total"] == 42
    assert out["results"]["b"]["incomplete"] is True
    assert out["results"]["c"]["error"] is None


def test_none_rows_are_normalised_to_an_empty_list():
    out = scrape_pool.gather([spec("a")], lambda s, c: (None, False, 0))
    assert out["results"]["a"]["rows"] == []
    assert out["collected"] == {}


def test_empty_run_is_silently_ok():
    out = scrape_pool.gather([], lambda s, c: ([], False, None))
    assert out == {"results": {}, "workers": 1, "plan": scrape_plan.build_waves([]),
                   "collected": {}}


# ──────────────────────────────────────────────────────────────
#  scrape_pool: отказ одного источника не роняет прогон
# ──────────────────────────────────────────────────────────────
def test_crash_of_one_source_does_not_take_the_run_down():
    """Тот самый класс аварии 21.10.2026: `int < dict` в мерже одного спека."""
    def collect(s, collected):
        if s.key == "boom":
            raise TypeError("'<' not supported between instances of 'int' and 'dict'")
        if s.key == "bad_spec":
            raise ValueError("не задан data_path")
        return [{"id": s.key}], False, None

    specs = [spec("ok1"), spec("boom"), spec("bad_spec"), spec("ok2")]
    out = scrape_pool.gather(specs, collect, workers=4)

    assert out["results"]["ok1"]["rows"] == [{"id": "ok1"}]
    assert out["results"]["ok2"]["rows"] == [{"id": "ok2"}]

    fatal = out["results"]["boom"]
    assert fatal["error"][0] == "fatal"
    assert "TypeError" in fatal["error"][1]
    assert "not supported" in fatal["trace"]
    assert fatal["incomplete"] and fatal["skipped"]

    spec_err = out["results"]["bad_spec"]
    assert spec_err["error"] == ("spec", "не задан data_path")
    assert "trace" not in spec_err          # текст и так понятный, трейс — шум


def test_systemexit_from_an_expired_token_is_contained():
    """`resolve_token()` делает sys.exit(1) — прогон из-за этого не рвётся."""
    def collect(s, collected):
        if s.key == "portal":
            sys.exit(1)
        return [{"id": s.key}], False, None

    out = scrape_pool.gather([spec("portal"), spec("gateway")], collect, workers=2)
    assert out["results"]["portal"]["error"][0] == "fatal"
    assert "SystemExit" in out["results"]["portal"]["error"][1]
    assert out["results"]["gateway"]["rows"] == [{"id": "gateway"}]


def test_keyboard_interrupt_is_not_reported_as_a_source_failure():
    """Ctrl+C — это «останови прогон», а не «один источник сломался».

    Пул ловит `BaseException`, и без явной оговорки SIGINT утонул бы в
    результате одного спека, а прогон послушно продолжил бы остальные
    двадцать минут.
    """
    def collect(s, collected):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scrape_pool.gather([spec("a"), spec("b")], collect, workers=2)


# ──────────────────────────────────────────────────────────────
#  scrape_pool: параллельность настоящая
# ──────────────────────────────────────────────────────────────
def test_sources_in_one_wave_really_run_together():
    """Барьер на три источника: по очереди он бы не сошёлся никогда.

    Именно ради этого и затевался пул: 20 страниц CRM-справочника и 47
    регионов шлюза ждали друг друга в очереди, хотя машина только смотрела
    в сеть.
    """
    barrier = threading.Barrier(3, timeout=20)

    def collect(s, collected):
        barrier.wait()
        return [{"id": s.key}], False, None

    out = scrape_pool.gather([spec("a"), spec("b"), spec("c")], collect,
                             workers=3)
    broken = [k for k, r in out["results"].items() if r["error"]]
    assert not broken, [out["results"][k]["error"] for k in broken]
    assert out["workers"] == 3
    assert len(out["collected"]) == 3


def test_workers_one_keeps_the_old_order_and_stays_in_the_main_thread():
    called = []
    idents = set()

    def collect(s, collected):
        called.append(s.key)
        idents.add(threading.get_ident())
        return [{"id": s.key}], False, None

    specs = [spec("z"), spec("a"), spec("m")]
    scrape_pool.gather(specs, collect, workers=1)
    assert called == ["z", "a", "m"], "в последовательном режиме порядок — как в очереди"
    assert idents == {threading.get_ident()}


def test_parallel_run_is_faster_than_the_sum_of_its_parts():
    """Смысл изменения в секундах, и они должны быть измеримы здесь же."""
    def collect(s, collected):
        time.sleep(0.25)
        return [{"id": s.key}], False, None

    specs = [spec(f"s{i}") for i in range(4)]
    started = time.monotonic()
    scrape_pool.gather(specs, collect, workers=4)
    elapsed = time.monotonic() - started
    assert elapsed < 0.25 * 4, f"параллельного сбора не вышло: {elapsed:.2f} с"


def test_dependency_chain_is_not_run_in_parallel_with_its_parent():
    """Вторая волна стартует только после первой: иначе дочка видит пустого родителя."""
    events = []

    def collect(s, collected):
        events.append((s.key, "in"))
        time.sleep(0.05)
        events.append((s.key, "out"))
        return [{"id": s.key}], False, None

    specs = [spec("regions"), spec("apartments", **SPLIT,
                                split_values_from="regions")]
    scrape_pool.gather(specs, collect, workers=4)
    assert events == [("regions", "in"), ("regions", "out"),
                      ("apartments", "in"), ("apartments", "out")]


# ──────────────────────────────────────────────────────────────
#  scrape_pool: дорожка Playwright
# ──────────────────────────────────────────────────────────────
def test_browser_sources_share_one_thread_and_never_overlap():
    """Sync-API Playwright привязан к треду: два browser-источника — один тред."""
    idents = []
    live = []
    overlaps = []
    lock = threading.Lock()

    def collect(s, collected):
        if not s.key.startswith("b"):
            return [{"id": s.key}], False, None   # HTTP-сосед едет параллельно
        with lock:
            idents.append(threading.get_ident())
            live.append(1)
            if len(live) > 1:
                overlaps.append(list(live))
        time.sleep(0.05)
        with lock:
            live.pop()
        return [{"id": s.key}], False, None

    specs = [spec("b1", fetch_mode="browser"), spec("b2", fetch_mode="browser"),
             spec("http1")]
    out = scrape_pool.gather(specs, collect, workers=2)

    assert not overlaps, "browser-источники пошли параллельно — Playwright бы упал"
    assert len(idents) == 2, idents
    assert len(set(idents)) == 1, idents
    assert idents[0] != threading.get_ident(), "выделенный тред не создан"
    assert out["results"]["b1"]["rows"] and out["results"]["b2"]["rows"]


def test_http_sources_still_run_while_the_browser_lane_works():
    """Выделенная дорожка не должна быть затычкой перед всей волной."""
    barrier = threading.Barrier(2, timeout=20)   # только HTTP-источники

    def collect(s, collected):
        if s.key == "browser_source":
            time.sleep(0.05)                     # браузер медлит
        else:
            barrier.wait()                       # HTTP-источники не ждут его
        return [{"id": s.key}], False, None

    specs = [spec("browser_source", fetch_mode="browser"), spec("a"), spec("b")]
    out = scrape_pool.gather(specs, collect, workers=2)
    broken = [k for k, r in out["results"].items() if r["error"]]
    assert not broken, [out["results"][k]["error"] for k in broken]


# ──────────────────────────────────────────────────────────────
#  scrape_log: лента, когда источников несколько
# ──────────────────────────────────────────────────────────────
@pytest.fixture()
def fresh_log():
    scrape_log.detach()
    try:
        yield
    finally:
        scrape_log.detach()


def test_progress_step_is_every_step_when_sequential(fresh_log):
    scrape_log.configure(False)
    assert scrape_log.progress_step(1367) == 1
    assert scrape_log.is_parallel() is False


def test_progress_step_is_about_twenty_lines_when_parallel(fresh_log):
    scrape_log.configure(True)
    assert scrape_log.progress_step(1367) == 50     # ~27 строк на источник
    assert scrape_log.progress_step(100) == 5
    assert scrape_log.progress_step(3) == 1
    assert scrape_log.progress_step(0) == 1
    assert scrape_log.progress_step(None) == 1
    assert scrape_log.progress_step("abc") == 1


def test_configure_off_removes_the_wrapper(fresh_log):
    scrape_log.configure(True)
    assert not isinstance(sys.__stdout__, scrape_log._PrefixedWriter)
    scrape_log.configure(False)
    assert not isinstance(sys.stdout, scrape_log._PrefixedWriter)


def test_lines_from_different_sources_are_not_interleaved(fresh_log, capsys):
    """Главный дефект параллельного вывода: `print` — это два write.

    Без обёртки строки рвутся друг о друга посередине, и в логе нельзя
    разобрать, кто что сказал.
    """
    scrape_log.configure(True)

    def speak(name):
        scrape_log.set_prefix(f"[{name}] ")
        for i in range(20):
            print(f"{name}-{i:02d} собрано строк: {i * 1000}")
    threads = [threading.Thread(target=speak, args=(n,))
               for n in ("apartments", "regions", "complexes", "lots")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    scrape_log.detach()

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 80, len(lines)
    for line in lines:
        assert line.startswith("["), repr(line)
        source = line[1:line.index("]")]
        body = line[line.index("]") + 2:]
        assert body.startswith(source), repr(line)   # строка целиком от одного
        assert "собрано строк:" in body, repr(line)


def test_carriage_return_progress_becomes_whole_lines(fresh_log, capsys):
    """`\\r`-прогресс перезаписывал одну строку; нескольким писателям это недоступно."""
    scrape_log.configure(True)
    scrape_log.set_prefix("[apartments] ")
    for i in (1, 2, 3):
        print(f"\r  📡 {i}/1367", end="")
    scrape_log.detach()
    out = capsys.readouterr().out
    assert "\r" not in out
    lines = [l for l in out.splitlines() if l.strip()]
    assert len(lines) == 3, lines


def test_flush_emits_the_unfinished_line(fresh_log, capsys):
    """Код повсеместно зовёт print(..., flush=True) — лента не замолчит."""
    scrape_log.configure(True)
    print("страница 1", end="", flush=True)
    mid = capsys.readouterr().out
    assert "страница 1" in mid, mid
    print(" — страница 2")
    assert "страница 2" in capsys.readouterr().out
    scrape_log.detach()


def test_stub_of_the_previous_source_is_not_glued_to_the_next(fresh_log, capsys):
    """Пул переиспользует треды: хвост прошлого источника обязан быть закрыт."""
    scrape_log.configure(True)
    print("незаконченный хвост apartments", end="")
    scrape_log.clear_thread()
    print("следующий источник")
    out = capsys.readouterr().out.splitlines()
    assert out == ["незаконченный хвост apartments", "следующий источник"], out
    scrape_log.detach()


def test_async_split_progress_survives_a_running_loop(fresh_log, capsys):
    """Корутины дробления печатаются из event loop'а потока-источника."""
    scrape_log.configure(True)
    scrape_log.set_prefix("[estates] ")

    async def page(i):
        print(f"\r  📡 {i}/5")

    async def run():
        await asyncio.wait_for(
            asyncio.gather(*(page(i) for i in range(1, 6))), timeout=10)

    asyncio.run(run())
    scrape_log.detach()
    lines = [l for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert len(lines) == 5, lines
    assert all(l.startswith("[estates] ") for l in lines), lines


# ──────────────────────────────────────────────────────────────
#  scrape_split: как часто обход дробления имеет право печатать
# ──────────────────────────────────────────────────────────────
class _FakeTimeout:
    def __init__(self, **kw):
        pass


class _FakeClientSession:
    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeAiohttp:
    """aiohttp нужен fetch_split_async только чтобы создать сессию."""

    ClientTimeout = _FakeTimeout
    ClientSession = _FakeClientSession


@pytest.fixture()
def offline_split(monkeypatch):
    """Обход дробления без сети: каждое значение отвечает одной строкой."""
    monkeypatch.setattr(scrape_split, "aiohttp", _FakeAiohttp)

    async def one(value, session, semaphore, spec_, base_url, row=None):
        await asyncio.sleep(0)
        return [{"id": value}], False, 200, None, 1

    monkeypatch.setattr(scrape_split, "_fetch_one_split", one)


def _split_spec():
    return spec("apartments", **SPLIT, concurrency=2)


def test_split_progress_prints_every_value_in_sequential_mode(
        offline_split, fresh_log, capsys):
    scrape_log.configure(False)
    asyncio.run(scrape_split.fetch_split_async(
        "https://gw.example/v1/estate/apartments", list(range(1, 41)),
        None, _split_spec()))
    out = capsys.readouterr().out
    assert out.count("— записей:") == 40, out     # живая строка на каждый шаг
    assert "\r" in out, "прогресс обязан перезаписывать себя, а не сыпать"


def test_split_progress_is_throttled_in_parallel_mode(
        offline_split, fresh_log, capsys):
    """200 значений × «каждый шаг» = двести строк на источник — каша вместо лога.

    В параллельном режиме прогресс режется примерно до двадцати строк: лента
    остаётся читаемой, а недобор по-прежнему видно по итоговой сводке.
    """
    scrape_log.configure(True)
    asyncio.run(scrape_split.fetch_split_async(
        "https://gw.example/v1/estate/apartments", list(range(1, 201)),
        None, _split_spec()))
    out = capsys.readouterr().out
    lines = out.count("— записей:")
    assert lines == 20, f"прогресса {lines} строк вместо ~20"
    assert "\r" not in out, "перетирать строку сверху нескольким источникам нельзя"
    assert "200/200" in out, "последний шаг обязан быть напечатан"
    scrape_log.detach()


# ──────────────────────────────────────────────────────────────
#  РУЧКИ УПРАВЛЕНИЯ И ИТОГ ПРОГОНА
# ──────────────────────────────────────────────────────────────
def test_cli_exposes_both_new_knobs():
    """Параллельность включена по умолчанию — но её должно быть видно и можно
    выключить одной кнопкой, если сервер начнёт отвечать 429."""
    from redcat.collection import scrape_cli
    p = scrape_cli.build_arg_parser()
    a = p.parse_args(["--source-workers", "3", "--host-inflight", "5"])
    assert (a.source_workers, a.host_inflight) == (3, 5)
    b = p.parse_args([])
    assert b.source_workers is None and b.host_inflight is None, \
        "без флагов решения принимают план и .env"


def test_lane_summary_reports_the_budget_work():
    from redcat.collection import redcat_scraper, scrape_hostlane

    scrape_hostlane.set_cap(2)
    scrape_hostlane.reset()
    gate = scrape_hostlane.gate_for_url("https://gw.example/v1/x")
    gate.acquire_sync()
    gate.note_overflow(time.monotonic() - 3)
    scrape_hostlane.snapshot()
    outcome = {"workers": 3, "plan": {"depth": 2}}
    lines = redcat_scraper.lane_summary(outcome)
    assert lines[0].startswith("🧵 Источников одновременно: 3 (волн: 2)"), lines
    assert any("gw.example" in l and "сверх бюджета прошло 1" in l for l in lines), lines

    # чистый прогон (никто не ждал слота) — одна строка, без шума
    scrape_hostlane.reset()
    assert len(redcat_scraper.lane_summary({"workers": 1, "plan": {"depth": 1}})) == 1

"""scrape_hostlane: общий бюджет одновременных запросов на хост.

Параллельный сбор (scrape_pool) умножил число живых запросов на число
источников, а лимиты у API общие для хоста. Лагерь и существует, чтобы
«параллельно» не означало «мгновенно забанено»: кап на хост действует и для
синхронных запросов (`requests` в треде), и для асинхронных (`aiohttp` в своём
event loop у каждого источника).

Что проверяется — ровно те свойства, ради которых слой написан:
  • пик одновременных занятий не превышает кап;
  • один бюджет видят sync- и async-пути из разных loop'ов и потоков;
  • слот возвращается по исключению, по отмене задачи и не сгорает на
    закрытом loop'е;
  • передача слота по очереди (FIFO) не завышает занятость и не голодает;
  • ожидание ограничено потолком: зависший хост не вешает прогон, лагерь
    переполняется с предупреждением;
  • кап = 0 выключает слой (поведение «как до параллельного сбора»).

Сети нет, паузы — доли секунды.
"""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from redcat.collection import scrape_hostlane as lane
from redcat.collection import scrape_http
from redcat.sources import registry as src

HOST_A = "https://api-a.example/v1/estate/objects"
HOST_B = "https://api-b.example/v1/estate/complexes"


@pytest.fixture(autouse=True)
def isolated_lane():
    """Свои лагеря в каждом тесте, глобальный кап возвращаем после."""
    previous = lane.cap()
    lane.set_cap(0)
    lane.reset()
    try:
        yield
    finally:
        lane.set_cap(previous)
        lane.reset()


# ──────────────────────────────────────────────────────────────
#  НАСТРОЙКА И ВЫКЛЮЧЕНИЕ
# ──────────────────────────────────────────────────────────────
def test_cap_zero_disables_the_layer_entirely():
    lane.set_cap(0)
    assert lane.gate_for_url(HOST_A) is None
    with lane.host_lane(HOST_A) as gate:          # no-op, ничего не занимаем
        assert gate is None


def test_cap_zero_leaves_async_path_alone_too():
    lane.set_cap(0)

    async def body():
        async with lane.host_lane_async(HOST_A) as gate:
            return gate

    assert asyncio.run(asyncio.wait_for(body(), timeout=5)) is None


@pytest.mark.parametrize("raw,expected", [
    ("8", 8), (8, 8), ("8.0", 8), (" 12 ", 12),
    ("", lane.DEFAULT_HOST_INFLIGHT), ("abc", lane.DEFAULT_HOST_INFLIGHT),
    (None, lane.DEFAULT_HOST_INFLIGHT), (-3, 0), (0, 0),
])
def test_set_cap_accepts_what_a_user_types(raw, expected):
    assert lane.set_cap(raw) == expected


def test_set_cap_rebuilds_already_created_gates():
    lane.set_cap(2)
    first = lane.gate_for_url(HOST_A)
    lane.set_cap(9)
    second = lane.gate_for_url(HOST_A)
    assert second is not first
    assert second.state()["cap"] == 9


def test_hosts_have_separate_budgets():
    lane.set_cap(1)
    a = lane.gate_for_url(HOST_A)
    b = lane.gate_for_url(HOST_B)
    assert a.acquire_sync() is True
    # второй хост не обязан ждать первый: у сервера свои лимиты
    assert b.acquire_sync() is True
    snap = lane.snapshot()
    assert set(snap) >= {"api-a.example", "api-b.example"}, snap
    a.release(); b.release()


# ──────────────────────────────────────────────────────────────
#  ПИК — ГЛАВНОЕ СВОЙСТВО БЮДЖЕТА
# ──────────────────────────────────────────────────────────────
def test_sync_requests_never_exceed_the_cap():
    lane.set_cap(2)
    gate = lane.gate_for_url(HOST_A)

    def worker():
        with lane.host_lane(HOST_A):
            time.sleep(0.02)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
        assert not t.is_alive(), "поток застрял в лагере"

    state = gate.state()
    assert state["peak"] <= 2, state
    assert state["requests"] == 8, state
    assert state["inflight"] == 0 and state["waiting"] == 0, state


def test_async_requests_in_one_loop_never_exceed_the_cap():
    lane.set_cap(3)
    gate = lane.gate_for_url(HOST_A)

    async def worker():
        async with lane.host_lane_async(HOST_A):
            await asyncio.sleep(0.02)

    async def run():
        await asyncio.wait_for(
            asyncio.gather(*(worker() for _ in range(12))), timeout=30)

    asyncio.run(run())
    state = gate.state()
    assert state["peak"] <= 3, state
    assert state["requests"] == 12, state
    assert state["inflight"] == 0, state


def test_two_event_loops_and_two_threads_share_one_budget():
    """Смешанный прогон: у каждого источника свой loop, часть ходит через requests.

    Именно так выглядит параллельный сбор, и именно здесь `asyncio.Semaphore`
    бесполезен: он не видит ни чужой event loop, ни синхронные запросы.
    Барьер внутри лагеря доказывает, что все четверо были в пути
    одновременно, а не по очереди.
    """
    lane.set_cap(4)
    gate = lane.gate_for_url(HOST_A)
    barrier = threading.Barrier(4, timeout=20)
    errors = []

    def sync_worker():
        try:
            with lane.host_lane(HOST_A):
                barrier.wait()
        except BaseException as e:                       # noqa: BLE001
            errors.append(e)

    def async_worker():
        try:
            async def body():
                async with lane.host_lane_async(HOST_A):
                    # барьер синхронный: выносим ожидание из loop, иначе
                    # он заблокировал бы единственный слот своего loop'а
                    await asyncio.to_thread(barrier.wait)
            asyncio.run(body())
        except BaseException as e:                       # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=f) for f in
               (sync_worker, sync_worker, async_worker, async_worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive(), "смешанный лагерь кого-то не выпустил"

    assert not errors, errors
    state = gate.state()
    assert state["peak"] == 4, state
    assert state["inflight"] == 0, state


def test_smaller_cap_serializes_the_same_four_requests():
    """Отрицательный контроль к предыдущему тесту.

    Без него «барьер сошёлся» можно было бы получить и при полностью
    последовательном лагере, если кап случайно больше числа участников.
    Здесь те же четыре запроса при капе 2 — пик обязан остаться равным капу.
    """
    lane.set_cap(2)
    gate = lane.gate_for_url(HOST_A)

    def worker():
        with lane.host_lane(HOST_A):
            time.sleep(0.02)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert gate.state()["peak"] <= 2, gate.state()


# ──────────────────────────────────────────────────────────────
#  ВОЗВРАТ СЛОТА
# ──────────────────────────────────────────────────────────────
def test_exception_inside_the_lane_returns_the_slot():
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    with pytest.raises(RuntimeError):
        with lane.host_lane(HOST_A):
            raise RuntimeError("источник упал посреди запроса")
    assert gate.state()["inflight"] == 0, "сбой источника забрал место у соседа"
    with lane.host_lane(HOST_A):                         # бюджет жив
        assert gate.state()["inflight"] == 1


def test_exception_inside_the_async_lane_returns_the_slot():
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)

    async def run():
        with pytest.raises(ValueError):
            async with lane.host_lane_async(HOST_A):
                raise ValueError("битый JSON")
        return gate.state()

    state = asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert state["inflight"] == 0
    assert gate.acquire_sync() is True                  # бюджет снова в игре
    gate.release()


def test_dead_waiters_in_the_queue_do_not_burn_the_slot():
    """Ожидателя с закрытым loop'ем разбудить нельзя — слот идёт следующему.

    Поток-источник может завершиться, пока его корутина стояла в очереди.
    Если бы передача «удалась» формально, слот сгорел бы на мёртвом
    участнике, и лагерь забился бы без единого живого запроса.
    """
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    assert gate.acquire_sync() is True                  # держатель

    dead_loop = asyncio.new_event_loop()
    dead = lane._Waiter(loop=dead_loop)
    dead_loop.close()
    live = lane._Waiter()
    gate.queue.extend([dead, live])

    gate.release()
    assert live.granted is True, "слот не дошёл до живого ожидателя"
    assert gate.state()["inflight"] == 1, gate.state()


def test_cancel_while_queued_leaves_the_budget_untouched(monkeypatch):
    monkeypatch.setattr(lane, "LANE_WAIT_SEC", 2.0)
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    gate.acquire_sync()

    async def run():
        task = asyncio.ensure_future(gate.acquire_async())
        await asyncio.sleep(0.02)                       # встал в очередь
        assert gate.state()["waiting"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return gate.state()

    state = asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert state["waiting"] == 0, state
    assert state["inflight"] == 1, state                # держатель цел
    gate.release()
    assert gate.state()["inflight"] == 0, state
    assert gate.acquire_sync() is True                  # слот свободен
    gate.release()


def test_cancel_after_transfer_returns_the_slot(monkeypatch):
    """Слот уже передан, но задачу отменили до возобновления — верните его.

    Порядок колбэков тут детерминирован: `release()` помечает слот переданным
    и лишь ставит в очередь `event.set()`, а `task.cancel()` прилетает раньше,
    чем loop успеет выполнить этот колбэк. Так попадает ровно в ветку
    `except CancelledError` с `waiter.granted == True`.
    """
    monkeypatch.setattr(lane, "LANE_WAIT_SEC", 2.0)
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    gate.acquire_sync()

    async def run():
        task = asyncio.ensure_future(gate.acquire_async())
        await asyncio.sleep(0.02)
        gate.release()                                  # передача слота
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return gate.state()

    state = asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert state["inflight"] == 0, state
    assert state["waiting"] == 0, state
    assert gate.acquire_sync() is True, "бюджет сгорел на отменённой задаче"
    gate.release()


# ──────────────────────────────────────────────────────────────
#  ПЕРЕДАЧА ПО ОЧЕРЕДИ (FIFO)
# ──────────────────────────────────────────────────────────────
def test_handoff_is_fifo_and_does_not_inflate_inflight():
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    assert gate.acquire_sync() is True                  # держатель

    order = []

    def worker(i):
        with lane.host_lane(HOST_A):
            order.append(i)
            time.sleep(0.01)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
        time.sleep(0.03)                                # очередь — по порядку старта
    assert gate.state()["waiting"] == 5, gate.state()

    gate.release()                                      # держатель отдаёт
    for t in threads:
        t.join(20)
        assert not t.is_alive(), "цепочка передач встала"

    state = gate.state()
    assert order == [0, 1, 2, 3, 4], order              # никто не обошёл и не голодал
    assert state["peak"] == 1, state                    # передачи не подняли занятость
    assert state["inflight"] == 0, state
    assert state["waited_requests"] == 5, state


def test_snapshot_reports_every_host():
    lane.set_cap(3)
    with lane.host_lane(HOST_A):
        with lane.host_lane(HOST_B):
            snap = lane.snapshot()
            assert snap["api-a.example"]["inflight"] == 1, snap
            assert snap["api-b.example"]["peak"] == 1, snap
            assert snap["api-a.example"]["cap"] == 3, snap


# ──────────────────────────────────────────────────────────────
#  ПОТОЛОК ОЖИДАНИЯ: ПЕРЕПОЛНЕНИЕ ВМЕСТО ЗАВИСАНИЯ
# ──────────────────────────────────────────────────────────────
def test_overflow_goes_through_instead_of_hanging(monkeypatch):
    """Забитый Retry-After хост не должен подвешивать прогон."""
    monkeypatch.setattr(lane, "LANE_WAIT_SEC", 0.05)
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    gate.acquire_sync()                                 # и не освобождает

    started = time.monotonic()
    with lane.host_lane(HOST_A):
        passed = time.monotonic() - started
    assert passed < 2.0, f"ждал(а) {passed:.1f} с вместо потолка 0.05 с"

    state = gate.state()
    assert state["overflow"] == 1, state
    assert state["requests"] == 2, state
    assert state["inflight"] == 1, state                # держатель + пришелец
    gate.release()
    assert gate.state()["inflight"] == 0, gate.state()  # пришелец вернулся


def test_async_overflow_goes_through_too(monkeypatch):
    monkeypatch.setattr(lane, "LANE_WAIT_SEC", 0.05)
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    gate.acquire_sync()

    async def run():
        async with lane.host_lane_async(HOST_A) as g:
            assert g is gate
        return gate.state()

    started = time.monotonic()
    state = asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert time.monotonic() - started < 2.0
    assert state["overflow"] == 1, state
    assert state["inflight"] == 1, state
    gate.release()


# ──────────────────────────────────────────────────────────────
#  ПРИВЯЗКА К ФЕТЧЕРАМ
# ──────────────────────────────────────────────────────────────
# Без этих тестов бюджет мог бы быть безупречной конструкцией, которую никто
# не использует: `with host_lane(url)` из scrape_http могут убрать при
# рефакторинге, и все тесты выше останутся зелёными.

class _SyncResponse:
    status_code = 200
    headers = {}
    content = b'{"items":[]}'


class _SyncSession:
    """`requests.Session` на минимуме: считает, сколько запросов в пути."""

    def __init__(self, hold=0.02):
        self.hold = hold
        self.lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.calls = 0

    def get(self, url, headers=None, timeout=None):
        with self.lock:
            self.calls += 1
            self.live += 1
            self.peak = max(self.peak, self.live)
        time.sleep(self.hold)
        with self.lock:
            self.live -= 1
        return _SyncResponse()


class _AsyncResponse:
    status = 200
    headers = {}

    def __init__(self, session):
        self._session = session

    async def read(self):
        await asyncio.sleep(self._session.hold)
        self._session.live -= 1
        return b'{"items":[]}'

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _AsyncSession:
    """`aiohttp.ClientSession` на минимуме — тот же учёт одновременности."""

    def __init__(self, hold=0.02):
        self.hold = hold
        self.live = 0
        self.peak = 0
        self.calls = 0

    def get(self, url, headers=None):
        self.calls += 1
        self.live += 1
        self.peak = max(self.peak, self.live)
        return _AsyncResponse(self)


def _http_spec(key):
    return SimpleNamespace(key=key, headers={}, fetch_strategy="http",
                           rate_limit_rps=0, circuit_breaker_failures=50,
                           circuit_breaker_cooldown_sec=1)


@pytest.fixture()
def no_rps():
    """Лимит частоты не должен влиять на тесты бюджета."""
    previous = scrape_http._rps_for
    scrape_http._rps_for = lambda spec: 0.0
    try:
        yield
    finally:
        scrape_http._rps_for = previous


def test_sync_fetcher_goes_through_the_host_cap(no_rps):
    lane.set_cap(2)
    gate = lane.gate_for_url(HOST_A)
    session = _SyncSession()

    def call(i):
        out = src.fetch_raw(f"{HOST_A}&p={i}", _http_spec(f"sync{i}"),
                            session=session)
        assert out["status"] == 200 and out["error"] is None

    threads = [threading.Thread(target=call, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
        assert not t.is_alive(), "фетчер застрял в лагере"

    assert session.calls == 6
    # если `with host_lane(url)` из фетчера пропадёт — пик станет 6
    assert gate.state()["peak"] <= 2, gate.state()
    assert gate.state()["requests"] == 6, gate.state()
    assert gate.state()["inflight"] == 0, gate.state()


def test_async_fetcher_goes_through_the_same_cap(no_rps):
    lane.set_cap(2)
    gate = lane.gate_for_url(HOST_A)
    session = _AsyncSession()

    async def call(i):
        out = await src.async_fetch_raw(
            f"{HOST_A}&p={i}", _http_spec(f"async{i}"), session=session)
        assert out["status"] == 200 and out["error"] is None

    async def run():
        await asyncio.wait_for(
            asyncio.gather(*(call(i) for i in range(6))), timeout=30)

    asyncio.run(run())
    assert session.calls == 6
    assert gate.state()["peak"] <= 2, gate.state()
    assert gate.state()["requests"] == 6, gate.state()
    assert gate.state()["inflight"] == 0, gate.state()


def test_fetcher_does_not_hold_the_slot_after_the_answer(no_rps):
    """Слот нужен на запрос + чтение тела, а не на разбор и паузу после 429."""
    lane.set_cap(1)
    gate = lane.gate_for_url(HOST_A)
    session = _SyncSession(hold=0.01)
    src.fetch_raw(HOST_A, _http_spec("one"), session=session)
    assert gate.state()["inflight"] == 0, gate.state()
    assert gate.state()["peak"] == 1, gate.state()

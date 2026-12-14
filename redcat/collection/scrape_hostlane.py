"""scrape_hostlane — общий бюджет одновременных запросов на один хост.

Зачем нужен отдельный слой
--------------------------
Раньше источников в прогоне было ровно столько, сколько можно подождать:
шаг «Сбор данных» шёл `for spec in specs`, и на хост одновременно летело не
больше `spec.concurrency` запросов — то есть 4 для шлюза кабинета. Как только
источники поехали параллельно, эта цифра перестала быть ограничением: четыре
источника по 4 слота — это уже 16 одновременных запросов к одному API, и
никакого отношения к настройкам спеков они больше не имеют. Ограничивать надо
ХОСТ, а не спек: лимит-то у сервера общий.

Та же причина, по которой `HostRateLimiters` в rate_limit.py держит один
бакет на хост: «лимит защищать надо ХОСТ, а не отдельный спек».

Что здесь происходит
--------------------
`_Gate` — счётчик занятых слотов с очередью ожидания. слот отдаётся
строго по очереди (FIFO) и передаётся ожидающему напрямую, поэтому не нужно
будить всех и смотреть, кто успеет схватить: ни thundering herd, ни голодания.

Ожидатели бывают двух видов, и это единственный нетривиальный момент:
  • синхронные (постраничный обход `fetch_pages` идёт в потоке через
    `requests`) — ждут на `threading.Event`;
  • асинхронные (обход дробления `fetch_split_async` живёт в event loop'е, и
    у каждого потока-источника свой loop) — ждут на `asyncio.Event`, который
    обязан быть создан и разбужен в СВОЁМ loop'e. Будить его из чужого потока
    можно только через `loop.call_soon_threadsafe`.

`asyncio.Semaphore` тут не подошёл бы: он привязан к одному event loop'у и не
увидел бы синхронных запросов вообще.

Прогон обязан остаться живым
---------------------------
Ждать слота мы можем вечно, а подвешивать сбор — нет. Поэтому у ожидания
есть потолок (`REDCAT_LANE_WAIT_SEC`): если за это время бюджет не освободился
(забитый Retry-After, зависшее соединение), запрос уходит всё равно, с
предупреждением в лог. Молча висеть полчаса — худший из возможных исходов;
один лишний запрос хост переживёт.

Кап = 0 полностью выключает механизм (контекст-менеджеры становятся no-op),
так что поведение «как раньше» остаётся достижимым одной переменной окружения.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import threading
import time
from redcat.collection.rate_limit import host_of

# По умолчанию 12: вчетверо больше того, что шлюз получал при последовательном
# переборе источников (concurrency=4 у одного спек), и заметно меньше потолка
# MAX_CONCURRENCY на один источник. Партнёрским API слой не мешает: у них
# собственный concurrency 1-3 и `rate_limit_rps`, то есть они упираются в свои
# лимиты раньше, чем в общий бюджет.
DEFAULT_HOST_INFLIGHT = int(os.environ.get("REDCAT_HOST_INFLIGHT", "12") or "0")

# Потолок ожидания слота. Дальше идём без места в бюджете — лучше один
# «лишний» запрос, чем зависший прогон.
LANE_WAIT_SEC = float(os.environ.get("REDCAT_LANE_WAIT_SEC", "600") or "600")

_LOCK = threading.Lock()
_GATES: dict = {}


class _Waiter:
    """Ожидание одного слота: либо поток, либо корутина."""

    __slots__ = ("kind", "loop", "event", "granted", "gone")

    def __init__(self, loop=None):
        self.kind = "async" if loop is not None else "sync"
        self.loop = loop
        self.event = asyncio.Event() if loop is not None else threading.Event()
        self.granted = False
        self.gone = False

    def wake(self):
        """Передать слот ожидателю. Из чужого потока — только через loop."""
        self.granted = True
        if self.kind == "sync":
            self.event.set()
            return True
        try:
            if self.loop.is_closed():
                return False
            self.loop.call_soon_threadsafe(self.event.set)
            return True
        except RuntimeError:  # loop уже закрыт (поток-источник завершился)
            return False


class _Gate:
    """Бюджет одновременных запросов на один хост."""

    def __init__(self, cap: int):
        self.cap = max(1, int(cap))
        self.inflight = 0
        self.peak = 0
        self.requests = 0
        self.waited_requests = 0
        self.waited_sec = 0.0
        self.overflow = 0          # прошли без слота, дождавшись потолка
        self.cond = threading.Condition(threading.Lock())
        self.queue = collections.deque()

    # ── учёт ────────────────────────────────────────────────
    def _begin_locked(self):
        """Новый запрос занял свободный слот."""
        self.inflight += 1
        if self.inflight > self.peak:
            self.peak = self.inflight
        self.requests += 1

    def _accepted_locked(self):
        """Слот ПЕРЕДАН освободившимся (`_free_locked` его не убавлял).

        Увеличивать `inflight` здесь нельзя — он весь время считался занятым,
        просто occupant сменился. Иначе каждая передача завышала бы занятость
        на единицу, и лагерь «забивался» бы без единого живого запроса.
        """
        self.requests += 1

    def _free_locked(self):
        """Освободить слот: первому в очереди он передаётся напрямую."""
        while self.queue:
            waiter = self.queue.popleft()
            if waiter.gone:      # отменённая задача — слот не ей
                continue
            if waiter.wake():
                return True
            # разбудить не удалось (loop закрылся) — слот не теряем,
            # пробуем следующего ожидателя.
            continue
        self.inflight -= 1
        return False

    # ── синхронный путь ─────────────────────────────────────
    def acquire_sync(self) -> bool:
        """Занять слот. True — по бюджету, False — прошли сверх лимита."""
        started = time.monotonic()
        with self.cond:
            if self.inflight < self.cap:
                self._begin_locked()
                return True
            waiter = _Waiter()
            self.queue.append(waiter)
        waiter.event.wait(LANE_WAIT_SEC)
        with self.cond:
            if waiter.granted:
                # слот передали нам: `inflight` при передаче не убывал,
                # поэтому учёт только по числу запросов
                waiter.granted = False
                self._accepted_locked()
                self.waited_requests += 1
                self.waited_sec += time.monotonic() - started
                return True
            waiter.gone = True
            try:
                self.queue.remove(waiter)
            except ValueError:
                pass
        # Не дождались — идём мимо бюджета, но не вешаем прогон.
        self.note_overflow(started)
        with self.cond:
            self._begin_locked()
        return False

    # ── асинхронный путь ────────────────────────────────────
    async def acquire_async(self) -> bool:
        """Тот же бюджет для корутины; ждёт в СВОЁМ event loop'е."""
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        with self.cond:
            if self.inflight < self.cap:
                self._begin_locked()
                return True
            waiter = _Waiter(loop=loop)
            self.queue.append(waiter)
        try:
            await asyncio.wait_for(waiter.event.wait(), timeout=LANE_WAIT_SEC)
        except asyncio.CancelledError:
            # Задачу отменили. Если слот уже был передан — вернуть его
            # бюджету, иначе он «сгорел» бы на мёртвом ожидателе.
            with self.cond:
                if waiter.granted:
                    waiter.granted = False
                    self._free_locked()
                else:
                    waiter.gone = True
                    try:
                        self.queue.remove(waiter)
                    except ValueError:
                        pass
            raise
        except TimeoutError:
            # Потолок ожидания. `asyncio.wait_for` переводит свою внутреннюю
            # отмену в `TimeoutError` (с 3.11 это и есть asyncio.TimeoutError),
            # а не в CancelledError — ловить надо именно его, иначе таймаут
            # вылетел бы из фетчера как падение источника.
            pass
        with self.cond:
            if waiter.granted:
                waiter.granted = False
                self._accepted_locked()
                self.waited_requests += 1
                self.waited_sec += time.monotonic() - started
                return True
            # Не дождались. Снимаем себя с очереди ОБЯЗАТЕЛЬНО: иначе
            # освободившийся слот передал бы место тому, кто уже ушёл по
            # переполнению, и слот сгорел бы навсегда.
            waiter.gone = True
            try:
                self.queue.remove(waiter)
            except ValueError:
                pass
        # Идём мимо бюджета, но не вешаем прогон — как в синхронном пути.
        self.note_overflow(started)
        with self.cond:
            self._begin_locked()
        return False

    # ── освобождение ────────────────────────────────────────
    def release(self):
        with self.cond:
            self._free_locked()

    def note_overflow(self, started):
        self.overflow += 1
        self.waited_sec += time.monotonic() - started
        logging.warning("Бюджет хост-лагеря исчерпан: ждали %.0f с — идём "
                        "сверх лимита (REDCAT_HOST_INFLIGHT=%d)",
                        time.monotonic() - started, self.cap)

    def state(self) -> dict:
        with self.cond:
            return {"cap": self.cap, "inflight": self.inflight,
                    "peak": self.peak, "waiting": len(self.queue),
                    "requests": self.requests,
                    "waited_requests": self.waited_requests,
                    "waited_sec": round(self.waited_sec, 1),
                    "overflow": self.overflow}


# ──────────────────────────────────────────────────────────────
#  РЕЕСТР ЛАГЕРЕЙ
# ──────────────────────────────────────────────────────────────
def cap() -> int:
    """Текущий бюджет одновременных запросов на хост (0 = слой выключен)."""
    with _LOCK:
        return _CAP


def set_cap(value) -> int:
    """Задать бюджет. Пересоздаёт уже созданные лагеры (прогон ещё не начался)."""
    global _CAP
    try:
        n = int(float(str(value).strip()))
    except (TypeError, ValueError):
        n = DEFAULT_HOST_INFLIGHT
    n = max(0, n)
    with _LOCK:
        _CAP = n
        _GATES.clear()
    return n


_CAP = DEFAULT_HOST_INFLIGHT


def gate_for_url(url: str) -> "_Gate | None":
    if _CAP <= 0:
        return None
    host = host_of(url)
    with _LOCK:
        gate = _GATES.get(host)
        if gate is None:
            gate = _Gate(_CAP)
            _GATES[host] = gate
        return gate


def snapshot() -> dict:
    """{хост: состояние} — для журнала прогона и экрана статуса."""
    with _LOCK:
        hosts = dict(_GATES)
    return {h: g.state() for h, g in hosts.items()}


def reset():
    """Очистить статистику (между прогонами/тестами)."""
    with _LOCK:
        _GATES.clear()


# ──────────────────────────────────────────────────────────────
#  КОНТЕКСТ-МЕНЕДЖЕРЫ
# ──────────────────────────────────────────────────────────────
@contextlib.contextmanager
def host_lane(url: str):
    """Занять слот хоста на время синхронного запроса.

    Держать надо ровно на запрос + чтение тела: пауза после 429, ретраи и
    парсинг JSON — вне лагеря, иначе одно медленное ожидание держало бы слот,
    которого не хватает остальным.
    """
    gate = gate_for_url(url)
    if gate is None:
        yield None
        return
    gate.acquire_sync()
    try:
        yield gate
    finally:
        gate.release()


@contextlib.asynccontextmanager
async def host_lane_async(url: str):
    """Асинхронный собрат `host_lane` — тот же бюджет, другой способ ждать."""
    gate = gate_for_url(url)
    if gate is None:
        yield None
        return
    await gate.acquire_async()
    try:
        yield gate
    finally:
        gate.release()
